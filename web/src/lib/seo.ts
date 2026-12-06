import type { Metadata } from "next";

export const SITE_URL = "https://kacigaya.github.io/webskrap";
export const SITE_NAME = "WebSkrap";
export const SOCIAL_IMAGE_URL = `${SITE_URL}/webskrap-og.png`;
export const DEFAULT_TITLE = "WebSkrap: Python Web Scraping and Browser Automation";
export const DEFAULT_DESCRIPTION =
  "Python web scraping and browser automation on real Chromium, with its own CDP client, persistent sessions, and an MCP server for LLM agents.";

export const SEO_KEYWORDS = [
  "web scraping",
  "web crawling",
  "Python web scraping",
  "Python web crawler",
  "Chrome DevTools Protocol scraping",
  "browser automation",
  "headless browser scraping",
  "scrape JavaScript pages",
  "AI web scraping",
  "LLM web scraping",
  "MCP scraping server",
  "Playwright alternative",
  "WebSkrap",
];

export function canonicalUrl(path = "/"): string {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  return `${SITE_URL}${normalized}`;
}

export function pageMetadata(
  path: string,
  title: string,
  description: string,
  type: "article" | "website" = "article",
): Metadata {
  const url = canonicalUrl(path);
  const titleAndSite = `${title} | ${SITE_NAME}`;
  const social = { title: titleAndSite, description };
  const article = type === "article";
  return {
    title,
    description,
    alternates: { canonical: url },
    openGraph: {
      ...social,
      type,
      ...(article && {
        url,
        siteName: SITE_NAME,
        images: [{ url: SOCIAL_IMAGE_URL, width: 1200, height: 630, alt: "WebSkrap documentation" }],
      }),
    },
    twitter: article
      ? { ...social, card: "summary_large_image", images: [SOCIAL_IMAGE_URL] }
      : { ...social, card: "summary" },
  };
}
