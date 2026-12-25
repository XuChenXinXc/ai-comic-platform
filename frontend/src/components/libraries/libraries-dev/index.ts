// 来源: Libraries.dev (libraries.dev · github.com/Jakubantalik/Libraries.dev)
// 协议: MIT
// ai-workbench 配方专用零 WebGL 冲突套装（全部为 CSS / Canvas 2D）：
//   - border-beam   AI 重点状态流光边框（本屏唯一边框流光）
//   - thinking-orbs AI 思考粒子球（Canvas 2D）
//   - bot-avatars   AI 制片协作者拟态头像（Canvas 2D）
//   - voice-glow    配音工作台声音光晕（VoiceBeam）
// 明确排除 metal-fx / img-fx，保证共享 WebGL2 预算仅由 liquid-glass 使用。

export {
  BorderBeam,
  type BorderBeamColorVariant,
  type BorderBeamProps,
  type BorderBeamSize,
} from "border-beam";
export {
  ThinkingOrb,
  type OrbSize,
  type OrbState,
  type OrbTheme,
  type ThinkingOrbProps,
} from "thinking-orbs";
export {
  BotAvatar,
  type BotAvatarProps,
  type BotAvatarState,
  type BotAvatarType,
} from "bot-avatars";
export {
  VoiceBeam,
  type VoiceBeamColorVariant,
  type VoiceBeamProps,
} from "voice-glow";
