import type { MetadataRoute } from "next";
import { getDocSlugs } from "@/lib/docs";
import { SITE_URL } from "@/lib/seo";

export const dynamic = "force-static";

export default function sitemap(): MetadataRoute.Sitemap {
  const docs = getDocSlugs().map((slug) => {
    const path = slug.length ? `/docs/${slug.join("/")}/` : "/docs/";
    return {
      url: `${SITE_URL}${path}`,
      changeFrequency: "weekly" as const,
      priority: slug.length ? 0.75 : 0.9,
    };
  });

  const routes: MetadataRoute.Sitemap = [
    { url: `${SITE_URL}/`, changeFrequency: "weekly", priority: 1 },
    { url: `${SITE_URL}/docs/benchmarks/`, changeFrequency: "monthly", priority: 0.6 },
    ...["privacy", "cookies", "terms", "legal-notice"].map((page) => ({
      url: `${SITE_URL}/${page}/`,
      changeFrequency: "yearly" as const,
      priority: 0.3,
    })),
  ];

  return [...routes, ...docs];
}
