export interface ComicStylePreset {
  id: string;
  label: string;
  tag: string;
  prompt: string;
}

/**
 * 面向 AI 漫剧生产的精选画风预设（支持 16:9 横屏为主，兼顾 9:16 竖屏）。
 */
export const COMIC_STYLE_PRESETS: ComicStylePreset[] = [
  {
    id: "semi-realistic-guoman",
    label: "半写实4K电影感国漫",
    tag: "仙侠/玄幻/精品横屏",
    prompt: "半写实高清4K电影质感国漫风",
  },
  {
    id: "modern-2d-guoman",
    label: "都市二维国漫",
    tag: "都市/甜宠/职场",
    prompt: "现代都市二维国漫风，清晰描线，柔和赛璐璐平涂",
  },
  {
    id: "painterly-25d",
    label: "2.5D国风厚涂",
    tag: "古风/武侠/悬疑",
    prompt: "2.5D国风厚涂动画，细腻光影层次，精致五官",
  },
  {
    id: "anime-cel",
    label: "日系番剧赛璐璐",
    tag: "热血/校园/轻喜",
    prompt: "日系番剧赛璐璐动画风，清晰描线，通透光影",
  },
  {
    id: "ink-guoman",
    label: "写意水墨国漫",
    tag: "志怪/武侠/国潮",
    prompt: "东方粗笔重彩·写意水墨二维国漫风",
  },
  {
    id: "webtoon-drama",
    label: "韩系条漫插画",
    tag: "逆袭/爽文/强对比",
    prompt: "韩系条漫精品插画风，高对比氛围光，锋利线条",
  },
];

export const ASPECT_RATIO_OPTIONS = [
  {
    value: "16:9",
    label: "16:9 横屏漫剧（推荐）",
    imageSize: "2560x1440",
    videoSize: "16:9",
  },
  {
    value: "9:16",
    label: "9:16 竖屏漫剧",
    imageSize: "1440x2560",
    videoSize: "9:16",
  },
] as const;
