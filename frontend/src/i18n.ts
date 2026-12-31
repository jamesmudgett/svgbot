import { createContext, useContext } from "react";
import messages from "./locales/messages.json";

export type Language = "en" | "es";
export type Message = keyof typeof messages;
export const LanguageContext = createContext<Language>("en");

export function initialLanguage(): Language {
  const preferred = localStorage.getItem("language") ?? navigator.language;
  return preferred.startsWith("es") ? "es" : "en";
}

export function useTranslate() {
  const lang = useContext(LanguageContext);
  return (key: Message, count?: number | string) => {
    const text = messages[key][lang === "en" ? 0 : 1];
    return count === undefined ? text : text.replace("{count}", String(count));
  };
}
