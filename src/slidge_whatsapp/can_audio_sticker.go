package whatsapp

// CAN sound stickers v1. WhatsApp sends "sound stickers" in a field that the vendored
// whatsmeow does not know yet:
//
//	Message #134 audioStickerMessage (FutureProofMessage)
//	  └─ #1 message: Message
//	       └─ #26 stickerMessage: StickerMessage
//	            └─ #26 audioMessage: AudioMessage   (unknown to this whatsmeow)
//
// Both media are ordinary encrypted WhatsApp media. The bridge unwraps the sticker so it is
// handled like any other sticker and, when its audio can be downloaded, delivers both files in
// one bounded package so the client keeps them together under a single message identity.

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
)

const (
	canAudioStickerMessageField = 134
	canStickerAudioField        = 26
	canSoundStickerMIME         = "application/x-can-sound-sticker"
	canSoundStickerExtension    = ".cansoundsticker"
	canSoundStickerMetadataName = "metadata.json"
	// A sound sticker is a small image and a few seconds of audio; anything larger is not one.
	maxSoundStickerAudioBytes = 4 * 1024 * 1024
)

// canSoundStickerMetadata describes the package for the client. Names are fixed so a client
// never has to trust paths coming from the network.
type canSoundStickerMetadata struct {
	Version     int    `json:"version"`
	Sticker     string `json:"sticker"`
	StickerMIME string `json:"sticker_mime"`
	Audio       string `json:"audio"`
	AudioMIME   string `json:"audio_mime"`
	Seconds     uint32 `json:"seconds,omitempty"`
	Animated    bool   `json:"animated"`
	Lottie      bool   `json:"lottie"`
	Description string `json:"description,omitempty"`
}

// canUnknownBytesField returns the last length-delimited occurrence of field num in raw
// unknown protobuf data (protobuf semantics: the last value wins).
func canUnknownBytesField(raw []byte, num protowire.Number) ([]byte, bool) {
	var found []byte
	ok := false
	for len(raw) > 0 {
		n, typ, size := protowire.ConsumeTag(raw)
		if size < 0 {
			return nil, false
		}
		raw = raw[size:]
		if n == num && typ == protowire.BytesType {
			value, m := protowire.ConsumeBytes(raw)
			if m < 0 {
				return nil, false
			}
			found, ok = value, true
			raw = raw[m:]
			continue
		}
		m := protowire.ConsumeFieldValue(n, typ, raw)
		if m < 0 {
			return nil, false
		}
		raw = raw[m:]
	}
	return found, ok
}

// canUnwrapAudioSticker returns the inner message of an audioStickerMessage wrapper, so that the
// rest of the bridge sees a regular sticker. Messages without the wrapper are returned as is.
func canUnwrapAudioSticker(msg *waE2E.Message) (*waE2E.Message, bool) {
	if msg == nil || msg.GetStickerMessage() != nil {
		return msg, false
	}
	raw, ok := canUnknownBytesField(msg.ProtoReflect().GetUnknown(), canAudioStickerMessageField)
	if !ok {
		return msg, false
	}
	var future waE2E.FutureProofMessage
	if proto.Unmarshal(raw, &future) != nil {
		return msg, false
	}
	inner := future.GetMessage()
	if inner.GetStickerMessage() == nil {
		return msg, false
	}
	// The wrapper's context (message secret, device list) belongs to the delivered message.
	if inner.MessageContextInfo == nil && msg.MessageContextInfo != nil {
		inner.MessageContextInfo = msg.MessageContextInfo
	}
	return inner, true
}

// canStickerAudio returns the downloadable audio embedded in a sticker, if any.
func canStickerAudio(sticker *waE2E.StickerMessage) *waE2E.AudioMessage {
	if sticker == nil {
		return nil
	}
	raw, ok := canUnknownBytesField(sticker.ProtoReflect().GetUnknown(), canStickerAudioField)
	if !ok {
		return nil
	}
	var audio waE2E.AudioMessage
	if proto.Unmarshal(raw, &audio) != nil {
		return nil
	}
	if len(audio.GetMediaKey()) == 0 || (audio.GetDirectPath() == "" && audio.GetURL() == "") {
		return nil
	}
	if audio.GetFileLength() > maxSoundStickerAudioBytes {
		return nil
	}
	return &audio
}

func canSoundStickerAudioName(mimeType string) string {
	base := strings.ToLower(getBaseMediaType(mimeType))
	switch base {
	case "audio/ogg", "audio/opus":
		return "audio.ogg"
	case "audio/mp4", "audio/aac", "audio/m4a":
		return "audio.m4a"
	case "audio/mpeg":
		return "audio.mp3"
	}
	return "audio" + extensionByType(base)
}

func canSoundStickerImageName(sticker *waE2E.StickerMessage, mimeType string) string {
	if sticker.GetIsLottie() {
		return "sticker.was"
	}
	if strings.EqualFold(getBaseMediaType(mimeType), "image/webp") {
		return "sticker.webp"
	}
	return "sticker" + extensionByType(getBaseMediaType(mimeType))
}

// canSoundStickerPackage stores the sticker, its audio and their metadata in one uncompressed
// ZIP: both media are already compressed and the package must stay quick to read.
func canSoundStickerPackage(sticker *waE2E.StickerMessage, stickerMIME string, stickerData []byte,
	audio *waE2E.AudioMessage, audioData []byte, description string) ([]byte, error) {
	meta := canSoundStickerMetadata{
		Version:     1,
		Sticker:     canSoundStickerImageName(sticker, stickerMIME),
		StickerMIME: stickerMIME,
		Audio:       canSoundStickerAudioName(audio.GetMimetype()),
		AudioMIME:   audio.GetMimetype(),
		Seconds:     audio.GetSeconds(),
		Animated:    sticker.GetIsAnimated(),
		Lottie:      sticker.GetIsLottie(),
		Description: description,
	}
	metaJSON, err := json.Marshal(meta)
	if err != nil {
		return nil, err
	}
	var buffer bytes.Buffer
	archive := zip.NewWriter(&buffer)
	for _, entry := range []struct {
		name string
		data []byte
	}{{canSoundStickerMetadataName, metaJSON}, {meta.Sticker, stickerData}, {meta.Audio, audioData}} {
		writer, err := archive.CreateHeader(&zip.FileHeader{Name: entry.name, Method: zip.Store})
		if err != nil {
			return nil, err
		}
		if _, err := writer.Write(entry.data); err != nil {
			return nil, err
		}
	}
	if err := archive.Close(); err != nil {
		return nil, err
	}
	return buffer.Bytes(), nil
}

// canAttachStickerAudio replaces a downloaded sticker attachment with a sound-sticker package
// when the sticker carries audio. Any failure keeps the plain sticker: losing the sound must
// never lose the message.
func canAttachStickerAudio(ctx context.Context, client *whatsmeow.Client,
	sticker *waE2E.StickerMessage, a Attachment) Attachment {
	audio := canStickerAudio(sticker)
	if audio == nil || len(a.Data) == 0 {
		return a
	}
	audioData, err := client.Download(ctx, audio)
	if err != nil || len(audioData) == 0 || len(audioData) > maxSoundStickerAudioBytes {
		client.Log.Warnf("CAN_SOUND_STICKER audio_unavailable class=%s", canAttachmentFailureClass(err))
		return a
	}
	description := strings.TrimSpace(strings.TrimPrefix(a.Caption, stickerCaptionMarker))
	data, err := canSoundStickerPackage(sticker, a.MIME, a.Data, audio, audioData, description)
	if err != nil {
		client.Log.Warnf("CAN_SOUND_STICKER package_failed")
		return a
	}
	a.Data, a.MIME = data, canSoundStickerMIME
	a.Filename = fmt.Sprintf("%x%s", sticker.GetFileSHA256(), canSoundStickerExtension)
	client.Log.Infof("CAN_SOUND_STICKER packaged audio_seconds=%d audio_bytes=%d", audio.GetSeconds(), len(audioData))
	return a
}
