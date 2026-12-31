import { useEffect, useState } from "react";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";
import { LanguageContext, initialLanguage, useTranslate } from "./i18n";
import { useService } from "./api/service";
import Footer from "./components/Footer";
import HomePage from "./pages/HomePage";
import DocsPage from "./pages/DocsPage";
import PrivacyPage from "./pages/PrivacyPage";
import TermsPage from "./pages/TermsPage";

function Header() {
  const t = useTranslate();
  const { pathname, hash } = useLocation();
  const inDocs = pathname.startsWith("/docs");
  const pricing = inDocs && hash === "#pricing";

  useEffect(() => {
    const target = document.getElementById(hash.slice(1));
    if (target) target.scrollIntoView();
    else window.scrollTo(0, 0);
  }, [pathname, hash]);

  return (
    <header className="site-header">
      <div className="shell">
        <Link to="/" className="wordmark">
          <img src="/assets/SvgBot.png" alt="" />
          <span>SvgBot</span>
        </Link>
        <nav aria-label={t("menu")}>
          <Link to="/" aria-current={pathname === "/" ? "page" : undefined}>{t("converter")}</Link>
          <Link to="/docs" aria-current={inDocs && !pricing ? "page" : undefined}>
            <span className="wide">{t("docs")}</span><span className="compact">{t("shortDocs")}</span>
          </Link>
          <Link to="/docs#pricing" aria-current={pricing ? "location" : undefined}>{t("pricing")}</Link>
          <a className="github" href="https://github.com/jamesmudgett/svgbot" target="_blank" rel="noreferrer">
            GitHub <ArrowUpRight size={16} />
          </a>
        </nav>
      </div>
    </header>
  );
}

function Pages() {
  const { pathname } = useLocation();
  const service = useService();
  return (
    <>
      {/* Keep an in-flight job and its download while reading the docs. */}
      <main hidden={pathname !== "/"}>
        <HomePage service={service} />
      </main>
      <Routes>
        <Route path="/" element={null} />
        <Route path="/docs" element={<DocsPage service={service} />} />
        <Route path="/terms" element={<TermsPage />} />
        <Route path="/privacy" element={<PrivacyPage />} />
      </Routes>
    </>
  );
}

export default function App() {
  const [language, setLanguage] = useState(initialLanguage);
  useEffect(() => {
    document.documentElement.lang = language;
    localStorage.setItem("language", language);
  }, [language]);

  return (
    <LanguageContext.Provider value={language}>
      <Header />
      <Pages />
      <Footer language={language} onLanguage={setLanguage} />
    </LanguageContext.Provider>
  );
}
