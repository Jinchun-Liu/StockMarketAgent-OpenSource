import type { Metadata } from "next";
import "@fontsource-variable/ibm-plex-sans/wght.css";
import "@fontsource-variable/noto-sans-sc/wght.css";
import "@fontsource/ibm-plex-mono/400.css";
import "./instrument.css";

import { AppShell } from "@/app/connected";

export const metadata: Metadata = {
  title: {
    default: "财经Agent · 金融研究工作台",
    template: "%s · 财经Agent",
  },
  description: "搜索一只 A 股，创建独立研究会话，并阅读证据约束的完整深度报告。",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body><AppShell>{children}</AppShell></body>
    </html>
  );
}
