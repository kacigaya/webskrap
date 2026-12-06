import Link from "next/link";

const DOCS_URL = "/docs";
const GITHUB_URL = "https://github.com/kacigaya/webskrap";
const PYPI_URL = "https://pypi.org/project/webskrap/";

const LINKS: { title: string; href: string; external?: boolean }[] = [
  { title: "Documentation", href: DOCS_URL },
  { title: "GitHub", href: GITHUB_URL, external: true },
  { title: "PyPI", href: PYPI_URL, external: true },
  { title: "Privacy", href: "/privacy" },
  { title: "Cookies", href: "/cookies" },
  { title: "Terms", href: "/terms" },
  { title: "Legal notice", href: "/legal-notice" },
];

export function SiteFooter() {
  return (
    <footer className="mt-auto border-t">
      <div className="mx-auto flex w-full max-w-5xl flex-col items-center justify-between gap-4 px-6 py-8 text-sm text-muted-foreground sm:flex-row">
        <span>© {new Date().getFullYear()} WebSkrap</span>
        <nav
          aria-label="Footer"
          className="flex flex-wrap items-center justify-center gap-x-5 gap-y-3"
        >
          {LINKS.map(({ title, href, external }) => {
            const Tag = external ? "a" : Link;
            return (
              <Tag key={href} href={href} className="hover:text-foreground">
                {title}
              </Tag>
            );
          })}
        </nav>
      </div>
    </footer>
  );
}
