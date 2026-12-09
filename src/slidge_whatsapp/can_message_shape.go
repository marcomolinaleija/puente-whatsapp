package whatsapp

// CAN message shape v1: describe protobuf structures that the bridge does not understand,
// such as new WhatsApp message types, without logging their content. Only field names or
// numbers, wire types, sizes, scalar values and MIME types are kept; text, URLs, keys,
// hashes and identifiers are reduced to their length.

import (
	"fmt"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/reflect/protoreflect"
)

const (
	canShapeMaxDepth      = 8
	canShapeMaxChars      = 6000
	canShapeLogsPerWindow = 20
	canShapeLogWindow     = 10 * time.Minute
)

var canShapeMIME = regexp.MustCompile(`^(audio|video|image|application|text)/[a-z0-9.+-]{1,64}(; ?codecs=[a-z0-9.,"-]{1,32})?$`)

var canShapeLimiter struct {
	sync.Mutex
	start time.Time
	count int
}

// canMessageNeedsShape reports whether a live message carries structure the bridge may be
// losing: unknown protobuf fields at the top level or inside a sticker, or a media stanza
// that produced no event.
func canMessageNeedsShape(evt *events.Message, kind EventKind) bool {
	if evt == nil || evt.Message == nil {
		return false
	}
	if kind == EventUnknown && evt.Info.MediaType != "" {
		return true
	}
	msg := evt.Message
	if inner, ok := canUnwrapAudioSticker(msg); ok {
		// The sound-sticker wrapper is understood; only report what is still unknown.
		if canHasUnknownExcept(msg.ProtoReflect().GetUnknown(), canAudioStickerMessageField) {
			return true
		}
		msg = inner
	}
	if len(msg.ProtoReflect().GetUnknown()) > 0 {
		return true
	}
	if sticker := msg.GetStickerMessage(); sticker != nil &&
		canHasUnknownExcept(sticker.ProtoReflect().GetUnknown(), canStickerAudioField) {
		return true
	}
	return false
}

// canHasUnknownExcept reports whether raw unknown data has any field other than known.
func canHasUnknownExcept(raw []byte, known protowire.Number) bool {
	for len(raw) > 0 {
		num, typ, n := protowire.ConsumeTag(raw)
		if n < 0 {
			return true
		}
		raw = raw[n:]
		m := protowire.ConsumeFieldValue(num, typ, raw)
		if m < 0 || num != known {
			return true
		}
		raw = raw[m:]
	}
	return false
}

func canAllowShapeLog(now time.Time) bool {
	canShapeLimiter.Lock()
	defer canShapeLimiter.Unlock()
	if canShapeLimiter.start.IsZero() || now.Sub(canShapeLimiter.start) >= canShapeLogWindow {
		canShapeLimiter.start, canShapeLimiter.count = now, 0
	}
	if canShapeLimiter.count >= canShapeLogsPerWindow {
		return false
	}
	canShapeLimiter.count++
	return true
}

// canMessageShapeLine returns the diagnostic line for a message, or "" when it is not needed
// or the rate limit has been reached.
func canMessageShapeLine(evt *events.Message, kind EventKind, now time.Time) string {
	if !canMessageNeedsShape(evt, kind) || !canAllowShapeLog(now) {
		return ""
	}
	var raw *waE2E.Message = evt.RawMessage
	if raw == nil {
		raw = evt.Message
	}
	return fmt.Sprintf(
		"CAN_MESSAGE_SHAPE dropped=%t type=%q mediatype=%q from_me=%t group=%t shape=%s",
		kind == EventUnknown, canShapeToken(evt.Info.Type), canShapeToken(evt.Info.MediaType),
		evt.Info.IsFromMe, evt.Info.IsGroup, canProtoShape(raw.ProtoReflect()),
	)
}

func canShapeToken(value string) string {
	if len(value) > 32 {
		return value[:32]
	}
	return value
}

func canProtoShape(m protoreflect.Message) string {
	var b strings.Builder
	canWriteProtoShape(&b, m, 0)
	if b.Len() > canShapeMaxChars {
		return b.String()[:canShapeMaxChars] + "…"
	}
	return b.String()
}

func canWriteProtoShape(b *strings.Builder, m protoreflect.Message, depth int) {
	if depth > canShapeMaxDepth || b.Len() > canShapeMaxChars {
		b.WriteString("…")
		return
	}
	first := true
	sep := func() {
		if !first {
			b.WriteByte(' ')
		}
		first = false
	}
	m.Range(func(fd protoreflect.FieldDescriptor, v protoreflect.Value) bool {
		sep()
		b.WriteString(string(fd.Name()))
		switch {
		case fd.IsMap():
			fmt.Fprintf(b, "{map:%d}", v.Map().Len())
		case fd.IsList():
			list := v.List()
			fmt.Fprintf(b, "[%d]", list.Len())
			if list.Len() > 0 && fd.Kind() == protoreflect.MessageKind {
				b.WriteByte('{')
				canWriteProtoShape(b, list.Get(0).Message(), depth+1)
				b.WriteByte('}')
			}
		case fd.Kind() == protoreflect.MessageKind || fd.Kind() == protoreflect.GroupKind:
			b.WriteByte('{')
			canWriteProtoShape(b, v.Message(), depth+1)
			b.WriteByte('}')
		case fd.Kind() == protoreflect.StringKind:
			canWriteString(b, v.String())
		case fd.Kind() == protoreflect.BytesKind:
			fmt.Fprintf(b, ":bytes%d", len(v.Bytes()))
		case fd.Kind() == protoreflect.EnumKind:
			fmt.Fprintf(b, "=%d", v.Enum())
		default:
			fmt.Fprintf(b, "=%v", v.Interface())
		}
		return b.Len() <= canShapeMaxChars
	})
	if unknown := m.GetUnknown(); len(unknown) > 0 {
		sep()
		b.WriteString("?{")
		canWriteRawShape(b, unknown, depth+1)
		b.WriteByte('}')
	}
}

func canWriteString(b *strings.Builder, value string) {
	if canShapeMIME.MatchString(value) {
		fmt.Fprintf(b, "=%q", value)
		return
	}
	fmt.Fprintf(b, ":str%d", len(value))
}

// canWriteRawShape walks unknown protobuf bytes. Printable data is treated as text; a 32-byte
// value (media keys and SHA-256 hashes) is never interpreted as a nested message.
func canWriteRawShape(b *strings.Builder, data []byte, depth int) {
	if depth > canShapeMaxDepth {
		b.WriteString("…")
		return
	}
	for i := 0; len(data) > 0 && b.Len() <= canShapeMaxChars; i++ {
		num, typ, n := protowire.ConsumeTag(data)
		if n < 0 {
			fmt.Fprintf(b, " !bytes%d", len(data))
			return
		}
		data = data[n:]
		if i > 0 {
			b.WriteByte(' ')
		}
		fmt.Fprintf(b, "#%d", num)
		switch typ {
		case protowire.VarintType:
			v, m := protowire.ConsumeVarint(data)
			if m < 0 {
				b.WriteString("!")
				return
			}
			fmt.Fprintf(b, "=%d", v)
			data = data[m:]
		case protowire.Fixed32Type:
			_, m := protowire.ConsumeFixed32(data)
			if m < 0 {
				b.WriteString("!")
				return
			}
			b.WriteString(":f32")
			data = data[m:]
		case protowire.Fixed64Type:
			_, m := protowire.ConsumeFixed64(data)
			if m < 0 {
				b.WriteString("!")
				return
			}
			b.WriteString(":f64")
			data = data[m:]
		case protowire.BytesType:
			v, m := protowire.ConsumeBytes(data)
			if m < 0 {
				b.WriteString("!")
				return
			}
			data = data[m:]
			switch {
			case len(v) > 0 && canPrintable(v):
				canWriteString(b, string(v))
			case len(v) != 32 && canLooksLikeMessage(v):
				b.WriteByte('{')
				canWriteRawShape(b, v, depth+1)
				b.WriteByte('}')
			default:
				fmt.Fprintf(b, ":bytes%d", len(v))
			}
		default:
			m := protowire.ConsumeFieldValue(num, typ, data)
			if m < 0 {
				b.WriteString("!")
				return
			}
			fmt.Fprintf(b, ":wire%d", typ)
			data = data[m:]
		}
	}
}

func canPrintable(v []byte) bool {
	if !utf8.Valid(v) {
		return false
	}
	for _, r := range string(v) {
		if r < 0x20 && r != '\n' && r != '\r' && r != '\t' {
			return false
		}
	}
	return true
}

func canLooksLikeMessage(v []byte) bool {
	if len(v) == 0 {
		return false
	}
	for len(v) > 0 {
		num, typ, n := protowire.ConsumeTag(v)
		if n < 0 || num > 1<<16 || typ == protowire.StartGroupType || typ == protowire.EndGroupType {
			return false
		}
		v = v[n:]
		m := protowire.ConsumeFieldValue(num, typ, v)
		if m < 0 {
			return false
		}
		v = v[m:]
	}
	return true
}
