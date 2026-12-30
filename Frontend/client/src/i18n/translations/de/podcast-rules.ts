import type { TranslationCatalog } from "@/i18n/types";

export const podcastRulesTranslations: TranslationCatalog = {
  Rules: "Regeln",
  "Edit rules": "Regeln bearbeiten",
  "Check rules": "Regeln prüfen",
  "Subscription rules": "Abo-Regeln",
  "With automatic processing on, only new matches enter the queue. Existing episodes and jobs stay unchanged.":
    "Bei aktiver Automatik merkt Scriber nur neue, passende Folgen vor. Bisherige Folgen und Aufträge bleiben unverändert.",
  "Automatic processing is off. Save the rules now and turn it on separately in this subscription.":
    "Die Automatik ist aus. Du kannst die Regeln speichern und die Automatik später im Abo einschalten.",
  "The saved rules could not be read. New episodes require a manual start until you save new rules.":
    "Die gespeicherten Regeln sind nicht lesbar. Bis du neue Regeln speicherst, kannst du neue Folgen nur manuell starten.",
  "Title includes any of": "Titel enthält mindestens einen Begriff",
  "Skip titles containing": "Titel mit diesen Begriffen überspringen",
  "e.g. Interview": "z. B. Interview",
  "e.g. Trailer": "z. B. Trailer",
  "One term per line. Leave empty to allow all titles. Matching ignores case. Exclusions take priority.":
    "Ein Begriff pro Zeile. Leer lassen für alle Titel. Groß- und Kleinschreibung ist egal. Ausschlüsse gehen vor.",
  "Maximum duration in minutes": "Höchstdauer in Minuten",
  "No limit": "Ohne Limit",
  "Feed duration does not cap costs. With a limit, start episodes with no duration manually.":
    "Die Dauer stammt aus dem Feed und ist kein Kostenlimit. Bei gesetztem Limit startest du Folgen ohne Zeitangabe manuell.",
  "Use up to 12 terms per field and up to 64 characters per term.":
    "Verwende pro Feld höchstens 12 Begriffe mit jeweils bis zu 64 Zeichen.",
  "Remove non-printable characters or retype the affected term.":
    "Entferne nicht druckbare Zeichen oder tippe den betroffenen Begriff neu ein.",
  "Enter a whole number from 1 to 1440 or leave the limit empty.":
    "Gib eine ganze Zahl von 1 bis 1440 ein oder lass das Limit leer.",
  "Preview of the latest 20 episodes": "Vorschau der letzten 20 Folgen",
  "Checking saved episodes…": "Gespeicherte Folgen werden geprüft …",
  "No episodes are saved for this subscription yet.": "Für dieses Abo sind noch keine Folgen gespeichert.",
  "Matching episodes · {{matched}} / {{count}}": "Treffer · {{matched}} / {{count}}",
  Matches: "Passt",
  Excluded: "Ausgeschlossen",
  "No title match": "Kein Treffer",
  "Too long": "Zu lang",
  "Duration unknown": "Dauer unbekannt",
  "Title missing or cut short · Manual only": "Titel fehlt oder ist gekürzt · Nur manuell",
  "May be an older episode · Manual only": "Eventuell ältere Folge · Nur manuell",
  "Cannot load the local preview. Check that the subscription still exists and try again.":
    "Die lokale Vorschau ist nicht verfügbar. Prüfe, ob das Abo noch besteht, und versuche es erneut.",
  "Rules and previews stay on this device. Automatic processing may send audio and text to your providers and incur charges.":
    "Regeln und Vorschau bleiben auf diesem Gerät. Bei der automatischen Verarbeitung können Audio und Text an deine Anbieter gehen und Kosten entstehen.",
  "Without filters, Scriber will queue new episodes it can identify reliably.":
    "Ohne Filter merkt Scriber alle eindeutig neuen Folgen automatisch vor.",
  "Clear rules": "Regeln leeren",
  "Save rules": "Regeln speichern",
  "Rules saved": "Regeln gespeichert",
  "Save not confirmed. Reopen the rules and check them before trying again.":
    "Speichern wurde nicht bestätigt. Öffne die Regeln erneut und prüfe sie vor einem weiteren Versuch.",
};
