import { Link } from "react-router-dom";
import { ChevronDown, Globe } from "lucide-react";
import { useTranslate, type Language } from "../i18n";

export default function Footer({ language, onLanguage }: {
  language: Language;
  onLanguage: (language: Language) => void;
}) {
  const t = useTranslate();
  return (
    <footer className="site-footer shell">
      <span>© {new Date().getFullYear()} SvgBot</span>
      <nav>
        <Link to="/terms">{t("terms")}</Link>
        <Link to="/privacy">{t("privacy")}</Link>
        <a className="compact" href="https://github.com/jamesmudgett/svgbot" target="_blank" rel="noreferrer">
          GitHub
        </a>
        <a href="https://x.com/_svgbot" target="_blank" rel="noreferrer">
          X
        </a>
      </nav>
      <label className="language">
        <Globe size={15} /> {language === "en" ? "English" : "Español"} <ChevronDown size={14} />
        <select aria-label={t("language")} value={language} onChange={e => onLanguage(e.target.value as Language)}>
          <option value="en">English</option>
          <option value="es">Español</option>
        </select>
      </label>
    </footer>
  );
}
