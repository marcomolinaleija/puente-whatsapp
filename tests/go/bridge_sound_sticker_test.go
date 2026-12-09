package whatsapp

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"io"
	"testing"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
)

// Fictitious media matching the shape captured from a real sound sticker (2026-12-09):
// Message #134 → #1 Message → #26 StickerMessage → #26 AudioMessage.
func soundStickerMessage(t *testing.T, audio *waE2E.AudioMessage) *waE2E.Message {
	t.Helper()
	sticker := &waE2E.StickerMessage{
		Mimetype: ptrTo("image/webp"), MediaKey: bytes.Repeat([]byte{1}, 32),
		DirectPath: ptrTo("/v/ficticio-sticker"), FileSHA256: bytes.Repeat([]byte{0xAB}, 32),
		IsAnimated: ptrTo(false), AccessibilityLabel: ptrTo("gato que saluda"),
	}
	if audio != nil {
		raw, err := proto.Marshal(audio)
		if err != nil {
			t.Fatal(err)
		}
		sticker.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 26, protowire.BytesType), raw))
	}
	wrapped, err := proto.Marshal(&waE2E.FutureProofMessage{Message: &waE2E.Message{StickerMessage: sticker}})
	if err != nil {
		t.Fatal(err)
	}
	msg := &waE2E.Message{MessageContextInfo: &waE2E.MessageContextInfo{MessageSecret: bytes.Repeat([]byte{2}, 32)}}
	msg.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 134, protowire.BytesType), wrapped))
	return msg
}

func soundStickerAudio() *waE2E.AudioMessage {
	return &waE2E.AudioMessage{
		Mimetype: ptrTo("audio/ogg; codecs=opus"), Seconds: ptrTo(uint32(6)), FileLength: ptrTo(uint64(23491)),
		MediaKey: bytes.Repeat([]byte{3}, 32), DirectPath: ptrTo("/v/ficticio-audio"),
	}
}

func TestCANSoundStickerUnwrapsWrapperAndFindsAudio(t *testing.T) {
	inner, ok := canUnwrapAudioSticker(soundStickerMessage(t, soundStickerAudio()))
	if !ok || inner.GetStickerMessage() == nil {
		t.Fatal("audioStickerMessage wrapper was not unwrapped")
	}
	if inner.GetStickerMessage().GetAccessibilityLabel() != "gato que saluda" {
		t.Fatal("sticker metadata lost while unwrapping")
	}
	if len(inner.GetMessageContextInfo().GetMessageSecret()) != 32 {
		t.Fatal("wrapper message context must be kept")
	}
	audio := canStickerAudio(inner.GetStickerMessage())
	if audio == nil || audio.GetSeconds() != 6 || audio.GetMimetype() != "audio/ogg; codecs=opus" ||
		audio.GetDirectPath() != "/v/ficticio-audio" {
		t.Fatalf("embedded audio not recovered: %v", audio)
	}
}

func TestCANSoundStickerIgnoresOrdinaryAndInvalidMessages(t *testing.T) {
	plain := &waE2E.Message{StickerMessage: &waE2E.StickerMessage{Mimetype: ptrTo("image/webp")}}
	if got, ok := canUnwrapAudioSticker(plain); ok || got != plain {
		t.Fatal("a regular sticker must stay untouched")
	}
	if canStickerAudio(plain.GetStickerMessage()) != nil {
		t.Fatal("a sticker without audio has no sound")
	}
	text := &waE2E.Message{Conversation: ptrTo("hola")}
	if _, ok := canUnwrapAudioSticker(text); ok {
		t.Fatal("text is not a sound sticker")
	}
	garbage := &waE2E.Message{}
	garbage.ProtoReflect().SetUnknown(protowire.AppendBytes(protowire.AppendTag(nil, 134, protowire.BytesType), []byte{0xff, 0xff}))
	if _, ok := canUnwrapAudioSticker(garbage); ok {
		t.Fatal("malformed wrapper must be rejected")
	}
	noKey := soundStickerAudio()
	noKey.MediaKey = nil
	inner, _ := canUnwrapAudioSticker(soundStickerMessage(t, noKey))
	if canStickerAudio(inner.GetStickerMessage()) != nil {
		t.Fatal("audio without media key cannot be downloaded")
	}
	huge := soundStickerAudio()
	huge.FileLength = ptrTo(uint64(maxSoundStickerAudioBytes + 1))
	inner, _ = canUnwrapAudioSticker(soundStickerMessage(t, huge))
	if canStickerAudio(inner.GetStickerMessage()) != nil {
		t.Fatal("oversized audio must be refused")
	}
	silent, ok := canUnwrapAudioSticker(soundStickerMessage(t, nil))
	if !ok || canStickerAudio(silent.GetStickerMessage()) != nil {
		t.Fatal("a wrapped sticker without audio is still delivered as a plain sticker")
	}
}

func TestCANSoundStickerPackageIsFixedAndComplete(t *testing.T) {
	sticker := &waE2E.StickerMessage{IsAnimated: ptrTo(true)}
	image, sound := []byte("RIFF-ficticio-webp"), []byte("OggS-ficticio")
	data, err := canSoundStickerPackage(sticker, "image/webp", image, soundStickerAudio(), sound, "gato que saluda")
	if err != nil {
		t.Fatal(err)
	}
	archive, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		t.Fatal(err)
	}
	files := map[string][]byte{}
	for _, file := range archive.File {
		if file.Method != zip.Store {
			t.Fatalf("%s must be stored without recompression", file.Name)
		}
		reader, err := file.Open()
		if err != nil {
			t.Fatal(err)
		}
		content, err := io.ReadAll(reader)
		reader.Close()
		if err != nil {
			t.Fatal(err)
		}
		files[file.Name] = content
	}
	if len(files) != 3 || !bytes.Equal(files["sticker.webp"], image) || !bytes.Equal(files["audio.ogg"], sound) {
		t.Fatalf("unexpected package entries: %v", len(files))
	}
	var meta canSoundStickerMetadata
	if err := json.Unmarshal(files["metadata.json"], &meta); err != nil {
		t.Fatal(err)
	}
	want := canSoundStickerMetadata{Version: 1, Sticker: "sticker.webp", StickerMIME: "image/webp", Audio: "audio.ogg",
		AudioMIME: "audio/ogg; codecs=opus", Seconds: 6, Animated: true, Description: "gato que saluda"}
	if meta != want {
		t.Fatalf("metadata = %+v", meta)
	}
	lottie := &waE2E.StickerMessage{IsLottie: ptrTo(true)}
	if canSoundStickerImageName(lottie, "application/was") != "sticker.was" {
		t.Fatal("a Lottie sticker keeps its package extension")
	}
}
