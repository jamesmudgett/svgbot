type LegalPageProps = {
  title: string;
  children: React.ReactNode;
};

export default function LegalPage({ title, children }: LegalPageProps) {
  return (
    <main className="legal-page" lang="en">
      <header className="legal-header">
        <h1>{title}</h1>
        <p className="legal-updated">Last updated: May 23, 2026</p>
      </header>
      <article className="legal-content">{children}</article>
    </main>
  );
}
