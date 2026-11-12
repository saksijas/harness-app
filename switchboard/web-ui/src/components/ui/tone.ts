// 083 T3: the six tones the primitives share, and the icon each one always carries
// (status is never colour alone: icon plus word).
import type { IconName } from "../icons";

export type Tone = "neutral" | "working" | "attention" | "success" | "danger" | "info";

export const TONE_ICON: Record<Tone, IconName> = {
  neutral: "dot",
  working: "spinner",
  attention: "hand",
  success: "check",
  danger: "alert",
  info: "info",
};

export const TONE_WORD: Record<Tone, string> = {
  neutral: "Neutral",
  working: "Working",
  attention: "Needs attention",
  success: "OK",
  danger: "Problem",
  info: "Info",
};
