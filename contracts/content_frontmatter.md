---
title: 10 平台采集正文统一 YAML Frontmatter 规范
domain: 内容资产元数据契约
source_bot: Antigravity
type: 元数据规范
status: 待验收
date: 2026-12-07
---

# 10 平台采集正文统一 YAML Frontmatter 规范

为确保未来个人工作台内容看板及 AI 二创检索能够统一解析 10 个平台的 Markdown 交付物，新增采集器（及存量采集器迭代时）输出的 Markdown 头部应包含以下最小公共元数据集合。存量历史文档若缺少部分字段，由 `hub/catalog.py` 扫描器在构建分片索引时自动按路径与正文启发式补全，**不强制改写存量历史文件**。

## 最小公共字段

```yaml
---
uid: "youtube:dQw4w9WgXcQ"       # 全局唯一标识：<platform>:<平台内ID>
platform: "youtube"              # wechat / zhihu / xhs / douyin / channels / youtube / x / quora / instagram / tiktok
region: "intl"                   # cn / intl
title: "内容标题"
author: "作者或频道名"
source_url: "https://..."        # 原文或原视频直达链接
media_type: "long_video"         # article / image_post / short_video / long_video / qa / tweet / other
published_at: "2026-12-06"       # 原内容发布日期或 ISO-8601 时间
collected_at: "2026-12-07T06:15:00+08:00"
has_transcript: true             # 是否包含视频/音频逐字稿
has_summary: true                # 是否包含核心文字总结
tags: ["AI", "财务信息化"]        # 可选：收藏夹名称或主题标签
---
```

## 正文结构建议（面向内容看板预览）

建议按以下二级标题约定组织正文，便于工作台直接抽离“核心总结”与“逐字稿”双栏对照：

- `## 核心总结`（文字总结稿）
- `## 正文内容` 或 `## 逐字稿`（原文/视频逐字稿）
- `## 关联素材`（本地图片/视频相对路径引用，严禁出现本机绝对路径）
