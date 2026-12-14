package whatsapp

// CAN bot trace v1: one diagnostic line per assistant message that reaches the
// adapter, telling whether it was forwarded or dropped. Dropped messages add the
// protobuf shape and the JSON field names of their payload. Text, identifiers,
// keys and URLs are never logged; partial "inner" updates are skipped.

import (
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const (
	canBotTraceMaxShape  = 2000
	canBotTraceMaxPaths  = 80
	canBotTraceMaxDepth  = 12
	canBotTracePerWindow = 60
	canBotTraceWindow    = 10 * time.Minute
)

var (
	canTraceKey = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]{0,39}$`)
	// Only these fields may show their value, and only when it looks like a protocol enum.
	canTraceEnumKeys = map[string]bool{"type": true, "event_type": true, "__typename": true, "lifecycle": true}
	canTraceEnum     = regexp.MustCompile(`^[A-Za-z][A-Za-z_.]{0,47}$`)
)

type canTraceLimiter struct {
	mutex sync.Mutex
	start time.Time
	count int
}

var canBotTraceLimiter canTraceLimiter

func (l *canTraceLimiter) allow(now time.Time) bool {
	l.mutex.Lock()
	defer l.mutex.Unlock()
	if l.start.IsZero() || now.Sub(l.start) >= canBotTraceWindow {
		l.start, l.count = now, 0
	}
	l.count++
	return l.count <= canBotTracePerWindow
}

// canBotTraceLine returns the diagnostic line of an assistant message, or "".
func canBotTraceLine(evt *events.Message, kind EventKind, now time.Time) string {
	if !canIsBotMessage(evt) || evt.Message == nil || evt.Info.MsgBotInfo.EditType == types.EditTypeInner ||
		!canBotTraceLimiter.allow(now) {
		return ""
	}
	dropped := kind == EventUnknown
	line := fmt.Sprintf("CAN_BOT_MESSAGE dropped=%t stage=%q target=%t from_me=%t",
		dropped, canShapeToken(string(evt.Info.MsgBotInfo.EditType)),
		evt.Info.MsgBotInfo.EditTargetID != "", evt.Info.IsFromMe)
	if !dropped {
		return line
	}
	shape := canProtoShape(evt.Message.ProtoReflect())
	if len(shape) > canBotTraceMaxShape {
		shape = shape[:canBotTraceMaxShape] + "…"
	}
	line += " shape=" + shape
	inner := canUnwrapBotMessage(evt.Message)
	if data := inner.GetProtocolMessage().GetAiMetadataOperation().GetHatchMetadataSync().GetData(); len(data) > 0 {
		line += " hatch=" + canJSONSkeleton(data)
	}
	if data := canBotRich(evt.Message).GetUnifiedResponse().GetData(); len(data) > 0 {
		line += " unified=" + canJSONSkeleton(data)
	}
	return line
}

// canJSONSkeleton lists the distinct field paths of a JSON document, without values.
func canJSONSkeleton(data []byte) string {
	var root any
	if json.Unmarshal(data, &root) != nil {
		return "invalid"
	}
	var paths []string
	seen := map[string]bool{}
	add := func(path string) {
		if !seen[path] && len(paths) < canBotTraceMaxPaths {
			seen[path] = true
			paths = append(paths, path)
		}
	}
	var walk func(value any, path string, depth int)
	walk = func(value any, path string, depth int) {
		if depth > canBotTraceMaxDepth || len(paths) >= canBotTraceMaxPaths {
			return
		}
		switch typed := value.(type) {
		case map[string]any:
			keys := make([]string, 0, len(typed))
			for key := range typed {
				keys = append(keys, key)
			}
			slices.Sort(keys)
			for _, key := range keys {
				name := key
				if !canTraceKey.MatchString(key) {
					name = "*"
				}
				child := strings.TrimPrefix(path+"."+name, ".")
				switch leaf := typed[key].(type) {
				case map[string]any, []any:
					walk(leaf, child, depth+1)
				case string:
					if canTraceEnumKeys[key] && canTraceEnum.MatchString(leaf) {
						add(child + "=" + leaf)
					} else {
						add(child)
					}
				default:
					add(child)
				}
			}
		case []any:
			for _, item := range typed {
				walk(item, path+"[]", depth+1)
			}
		}
	}
	walk(root, "", 0)
	return "{" + strings.Join(paths, " ") + "}"
}
