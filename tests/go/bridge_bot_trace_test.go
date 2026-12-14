package whatsapp

import (
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/proto/waAICommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

func TestCANBotTraceTellsDroppedMessagesWithoutContent(t *testing.T) {
	canBotTraceLimiter = canTraceLimiter{}
	now := time.Now()
	unified := []byte(`{"sections":[{"type":"nuevo_tipo","title":"secreto ficticio","5550100":"otro secreto"}]}`)
	rich := &waE2E.Message{RichResponseMessage: &waE2E.AIRichResponseMessage{
		UnifiedResponse: &waAICommon.AIRichResponseUnifiedResponse{Data: unified},
	}}
	line := canBotTraceLine(canMetaAIBotEvent(types.EditTypeFull, "", rich), EventUnknown, now)
	for _, want := range []string{"dropped=true", `stage="full"`, "target=false", "sections[].type=nuevo_tipo", "sections[].title", "sections[].*"} {
		if !strings.Contains(line, want) {
			t.Fatalf("missing %q in %s", want, line)
		}
	}
	for _, secret := range []string{"secreto", "5550100", "BOTMSG2"} {
		if strings.Contains(line, secret) {
			t.Fatalf("trace leaked %q: %s", secret, line)
		}
	}

	text := &waE2E.Message{Conversation: proto.String("texto secreto")}
	line = canBotTraceLine(canMetaAIBotEvent(types.EditTypeFirst, "", text), EventMessage, now)
	if !strings.Contains(line, "dropped=false") || strings.Contains(line, "shape=") || strings.Contains(line, "secreto") {
		t.Fatalf("unexpected forwarded trace %q", line)
	}
	if line := canBotTraceLine(canMetaAIBotEvent(types.EditTypeInner, "X", text), EventUnknown, now); line != "" {
		t.Fatalf("partial updates must not be traced: %s", line)
	}
	person := canMetaAIBotEvent("", "", text)
	person.Info.Sender = types.NewJID("5550101", types.DefaultUserServer)
	person.Info.Chat = person.Info.Sender
	if line := canBotTraceLine(person, EventUnknown, now); line != "" {
		t.Fatalf("messages from people must not be traced: %s", line)
	}

	for range canBotTracePerWindow {
		canBotTraceLine(canMetaAIBotEvent(types.EditTypeFirst, "", text), EventMessage, now)
	}
	if line := canBotTraceLine(canMetaAIBotEvent(types.EditTypeFirst, "", text), EventMessage, now); line != "" {
		t.Fatalf("trace must be rate limited")
	}
	if line := canBotTraceLine(canMetaAIBotEvent(types.EditTypeFirst, "", text), EventMessage, now.Add(canBotTraceWindow)); line == "" {
		t.Fatalf("a new window must trace again")
	}
	if canJSONSkeleton([]byte("no json")) != "invalid" {
		t.Fatalf("invalid JSON must be reported as such")
	}
}

func TestCANWASAScanRetriesOnlyFailedCollections(t *testing.T) {
	regular, high := appstate.WAPatchRegular, appstate.WAPatchRegularHigh
	var calls [][]appstate.WAPatchName
	scan := func(_ int, pending []appstate.WAPatchName) []appstate.WAPatchName {
		calls = append(calls, slices.Clone(pending))
		if len(calls) == 1 {
			return []appstate.WAPatchName{high}
		}
		return nil
	}
	needed := func() bool { return true }
	canRetryWASAScan(context.Background(), make([]time.Duration, 4), []appstate.WAPatchName{regular, high}, needed, scan)
	if len(calls) != 2 || len(calls[0]) != 2 || !slices.Equal(calls[1], []appstate.WAPatchName{high}) {
		t.Fatalf("expected one retry of the failed collection, got %v", calls)
	}

	// Permanent failures stop with the delays.
	attempts := 0
	fail := func(_ int, pending []appstate.WAPatchName) []appstate.WAPatchName { attempts++; return pending }
	canRetryWASAScan(context.Background(), make([]time.Duration, 3), []appstate.WAPatchName{regular}, needed, fail)
	if attempts != 3 {
		t.Fatalf("expected bounded attempts, got %d", attempts)
	}

	// Nothing is read once the root is known or the session ends.
	canRetryWASAScan(context.Background(), make([]time.Duration, 3), []appstate.WAPatchName{regular}, func() bool { return false }, fail)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	canRetryWASAScan(ctx, []time.Duration{time.Hour}, []appstate.WAPatchName{regular}, needed, fail)
	if attempts != 3 {
		t.Fatalf("scan ran when it was not needed")
	}
}
