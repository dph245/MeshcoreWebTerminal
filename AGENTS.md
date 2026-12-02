# MeshCore Web Terminal

## Projektstruktur und Tests

- `server/app.py` enthält das FastAPI-Backend mit SQLite-Persistenz und SSE für Live-Updates. Der Companion ist per TCP angebunden.
- Die Oberfläche liegt in `static/` und verwendet Vanilla-JavaScript ohne Buildschritt.
- Die Testbefehle und Voraussetzungen stehen im Abschnitt „Tests“ der `README.md`. Führe Playwright-Skripte aus `tests/` bei Bedarf separat aus. Simulierte Tests belegen das Verhalten der Anwendung, Funk- und Firmwareverhalten erfordern eine Geräteprüfung.
- Favoriten sind Bit 0 der Companion-Kontaktflags. Der Schreibbefehl überträgt den ganzen Kontakt, daher vor Änderungen den aktuellen Datensatz per vollständigem Schlüssel lesen. Ein `NEW_CONTACT`-Push kann auch ein gefiltertes Advert melden und belegt keinen Eintrag im Kontaktbuch.
- Die Kontaktübernahme kombiniert Bit 0 von `SELF_INFO.manual_add_contacts` mit der Maske aus `GET_AUTOADD_CONFIG`. Der TCP-Adapter bewahrt das Originalbyte, weil `meshcore_py` daraus einen Bool macht. Das optionale Hop-Byte ist 0 für unbegrenzt und sonst um eins größer als die Hop-Zahl. Siehe „Kontakte verwalten“ in der `README.md` und `tests/test_contact_settings.py`.
- Channel-Nachrichtenframes liefern Hop-Anzahl und Hashbreite. Die Knotenfolge stammt aus `RX_LOG_DATA`; `meshcore_py` kann dabei eine spätere Weiterleitung derselben Nachricht auswählen. Das Backend kann fehlende Pfade aus einem passenden Funklog in beiden Ereignisreihenfolgen ergänzen. Ein gespeicherter Scope allein belegt keine passende Knotenfolge. Siehe `tests/test_app.py`.

## Pflege dieser Datei

- Prüfe nach jedem Sprint eigenständig, welche bestätigten Erkenntnisse zu Architektur, Konventionen, Tests oder wiederkehrenden Stolperfallen zukünftige Arbeiten erleichtern.
- Ergänze oder präzisiere relevante Hinweise knapp und technisch nachvollziehbar. Verweise auf vorhandene Dokumentation, um Dopplungen zu vermeiden. Temporäre Fehler und Sprint-Protokolle gehören in die Sprint-Zusammenfassung.
- Prüfe vorhandene Hinweise auf Widersprüche und veraltete Angaben. Bewahre bestehende Anweisungen, solange sie gelten, und korrigiere oder entferne sie erst, wenn die Abweichung belegt ist.
- Erwähne Änderungen an `AGENTS.md` kurz in der Sprint-Zusammenfassung.
