package whatsapp

import (
	"bytes"
	"encoding/hex"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
)

// Fictitious secrets: the shape must report their size, never their value.
var shapeKey = bytes.Repeat([]byte{0xA5}, 32)

const (
	shapeLabel = "sticker ficticio de prueba"
	shapePath  = "/v/t62.15575-24/ficticio.enc"
)

func resetShapeLimiter() {
	canShapeLimiter.Lock()
	canShapeLimiter.start, canShapeLimiter.count = time.Time{}, 0
	canShapeLimiter.Unlock()
}

func shapeAudio(t *testing.T) []byte {
	t.Helper()
	data, err := proto.Marshal(&waE2E.AudioMessage{
		Mimetype: ptrTo("audio/ogg; codecs=opus"), Seconds: ptrTo(uint32(4)),
		MediaKey: shapeKey, FileSHA256: shapeKey, DirectPath: ptrTo(shapePath),
	})
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func shapeSticker() *waE2E.StickerMessage {
	return &waE2E.StickerMessage{
		Mimetype: ptrTo("image/webp"), IsAnimated: ptrTo(true), MediaKey: shapeKey,
		DirectPath: ptrTo(shapePath), AccessibilityLabel: ptrTo(shapeLabel),
	}
}

func assertShapeHidesContent(t *testing.T, line string) {
	t.Helper()
	for _, secret := range []string{shapeLabel, shapePath, hex.EncodeToString(shapeKey), string(shapeKey)} {
		if strings.Contains(line, secret) {
			t.Fatalf("shape leaked content %q: %s", secret, line)
		}
	}
}

func TestCANMessageShapeReportsAudioInsideSticker(t *testing.T) {
	resetShapeLimiter()
	sticker := shapeSticker()
	// Field 26 (audio) is understood; an extra unknown field must still be reported.
	unknown := protowire.AppendBytes(protowire.AppendTag(nil, 26, protowire.BytesType), shapeAudio(t))
	unknown = protowire.AppendVarint(protowire.AppendTag(unknown, 99, protowire.VarintType), 1)
	sticker.ProtoReflect().SetUnknown(unknown)
	evt := &events.Message{Message: &waE2E.Message{StickerMessage: sticker}}
	evt.Info.Type, evt.Info.MediaType = "media", "sticker"
	line := canMessageShapeLine(evt, EventMessage, time.Now())
	for _, want := range []string{"dropped=false", `mediatype="sticker"`, "stickerMessage{", `mimetype="image/webp"`,
		"?{#26{", `"audio/ogg; codecs=opus"`, "#5=4", "bytes32", "#99=1"} {
		if !strings.Contains(line, want) {
			t.Fatalf("missing %q in %s", want, line)
		}
	}
	assertShapeHidesContent(t, line)
}

func TestCANMessageShapeReportsUnknownTopLevelWrapper(t *testing.T) {
	resetShapeLimiter()
	inner, err := proto.Marshal(&waE2E.Message{StickerMessage: shapeSticker()})
	if err != nil {
		t.Fatal(err)
	}
	future := protowire.AppendBytes(protowire.AppendTag(nil, 1, protowire.BytesType), inner)
	future = protowire.AppendBytes(protowire.AppendTag(future, 2, protowire.BytesType), shapeAudio(t))
	msg := &waE2E.Message{}
	msg.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 134, protowire.BytesType), future))
	device := &waE2E.Message{DeviceSentMessage: &waE2E.DeviceSentMessage{Message: msg}}
	evt := &events.Message{Message: msg, RawMessage: device}
	evt.Info.IsFromMe, evt.Info.MediaType = true, "user_created_sticker"
	evt.Info.Chat = types.NewJID("5210000000000", types.DefaultUserServer)
	line := canMessageShapeLine(evt, EventUnknown, time.Now())
	for _, want := range []string{"dropped=true", "from_me=true", "deviceSentMessage{", "?{#134{#1{#26{", `"image/webp"`,
		`"audio/ogg; codecs=opus"`} {
		if !strings.Contains(line, want) {
			t.Fatalf("missing %q in %s", want, line)
		}
	}
	if strings.Contains(line, "5210000000000") {
		t.Fatalf("shape leaked chat identity: %s", line)
	}
	assertShapeHidesContent(t, line)
}

func TestCANMessageShapeIgnoresKnownMessagesAndIsRateLimited(t *testing.T) {
	resetShapeLimiter()
	plain := &events.Message{Message: &waE2E.Message{Conversation: ptrTo("hola")}}
	if canMessageShapeLine(plain, EventMessage, time.Now()) != "" {
		t.Fatal("known message must not be logged")
	}
	control := &events.Message{Message: &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{}}}
	if canMessageShapeLine(control, EventUnknown, time.Now()) != "" {
		t.Fatal("dropped control message without media must not be logged")
	}
	media := &events.Message{Message: &waE2E.Message{}}
	media.Info.MediaType = "sticker"
	now := time.Now()
	for i := 0; i < canShapeLogsPerWindow; i++ {
		if canMessageShapeLine(media, EventUnknown, now) == "" {
			t.Fatalf("log %d suppressed too early", i)
		}
	}
	if canMessageShapeLine(media, EventUnknown, now) != "" {
		t.Fatal("rate limit not applied")
	}
	if canMessageShapeLine(media, EventUnknown, now.Add(canShapeLogWindow)) == "" {
		t.Fatal("rate limit window did not reset")
	}
}

func TestCANMessageShapeSkipsUnderstoodSoundSticker(t *testing.T) {
	resetShapeLimiter()
	sticker := shapeSticker()
	sticker.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 26, protowire.BytesType), shapeAudio(t)))
	inner, err := proto.Marshal(&waE2E.FutureProofMessage{Message: &waE2E.Message{StickerMessage: sticker}})
	if err != nil {
		t.Fatal(err)
	}
	msg := &waE2E.Message{}
	msg.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 134, protowire.BytesType), inner))
	evt := &events.Message{Message: msg}
	evt.Info.MediaType = "user_created_sticker"
	if line := canMessageShapeLine(evt, EventMessage, time.Now()); line != "" {
		t.Fatalf("an understood sound sticker must not be logged: %s", line)
	}
}
