package whatsmeow

// CAN bot trace v1: record that WhatsApp delivered an assistant stanza to this
// device, before decryption. Only protocol tokens are logged, never identifiers.

import (
	"regexp"
	"strings"
	"time"

	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/types"
)

var canStanzaToken = regexp.MustCompile(`^[a-z_-]{1,24}$`)

func canSafeToken(value string) string {
	if value == "" || canStanzaToken.MatchString(value) {
		return value
	}
	return "?"
}

// canBotStanzaParts returns the child tags, with the type of encrypted ones.
func canBotStanzaParts(node *waBinary.Node) string {
	var parts []string
	for _, child := range node.GetChildren() {
		part := canSafeToken(child.Tag)
		if child.Tag == "enc" || child.Tag == "unavailable" {
			part += ":" + canSafeToken(child.AttrGetter().OptionalString("type"))
		}
		if len(parts) < 12 {
			parts = append(parts, part)
		}
	}
	return strings.Join(parts, ",")
}

func (cli *Client) canTraceBotStanza(info *types.MessageInfo, node *waBinary.Node) {
	if !info.Sender.IsBot() && !info.Chat.IsBot() || info.MsgBotInfo.EditType == types.EditTypeInner {
		return
	}
	cli.Log.Infof("CAN_BOT_STANZA stage=%q type=%q category=%q edit_target=%t meta_target=%t from_me=%t age=%ds parts=%s",
		canSafeToken(string(info.MsgBotInfo.EditType)), canSafeToken(info.Type), canSafeToken(info.Category),
		info.MsgBotInfo.EditTargetID != "", info.MsgMetaInfo.TargetID != "", info.IsFromMe,
		int(time.Since(info.Timestamp).Seconds()), canBotStanzaParts(node))
}
