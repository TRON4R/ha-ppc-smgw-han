
# ha-ppc-smgw-han

<img src="custom_components/smgw_han/brand/icon.png" alt="SMGW Icon" width="128" align="left" style="margin-right: 16px;">

[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration) [![Downloads über GitHub-Releases](https://img.shields.io/github/downloads/TRON4R/ha-ppc-smgw-han/total?label=Downloads%20seit%2008%2F2026&color=41BDF5&logo=github&logoColor=white)](https://github.com/TRON4R/ha-ppc-smgw-han/releases) [![Downloads der aktuellen Version](https://img.shields.io/github/downloads/TRON4R/ha-ppc-smgw-han/latest/total?label=Downloads%20aktuelle%20Version&color=41BDF5&logo=github&logoColor=white)](https://github.com/TRON4R/ha-ppc-smgw-han/releases/latest) [![GitHub-Sterne](https://img.shields.io/github/stars/TRON4R/ha-ppc-smgw-han?style=social&label=Sterne&logo=data%3Aimage%2Fsvg%2Bxml%3Bbase64%2CPHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAxNiAxNiI%2BPHBhdGggZmlsbD0iI0VBQzU0RiIgc3Ryb2tlPSIjQjg4NjBCIiBzdHJva2Utd2lkdGg9Ii42IiBkPSJNOCAuMjVhLjc1Ljc1IDAgMCAxIC42NzMuNDE4bDEuODgyIDMuODE1IDQuMjEuNjEyYS43NS43NSAwIDAgMSAuNDE2IDEuMjc5bC0zLjA0NiAyLjk3LjcxOSA0LjE5MmEuNzUxLjc1MSAwIDAgMS0xLjA4OC43OTFMOCAxMi4zNDdsLTMuNzY2IDEuOThhLjc1Ljc1IDAgMCAxLTEuMDg4LS43OWwuNzItNC4xOTRMLjgxOCA2LjM3NGEuNzUuNzUgMCAwIDEgLjQxNi0xLjI4bDQuMjEtLjYxMUw3LjMyNy42NjhBLjc1Ljc1IDAgMCAxIDggLjI1WiIvPjwvc3ZnPg%3D%3D)](https://github.com/TRON4R/ha-ppc-smgw-han/stargazers) [![Buy me a coffee](https://img.shields.io/badge/Buy_me_a_coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/tronar)

<!--
Der Analytics-Zähler bleibt vorerst deaktiviert: Home Assistant Analytics
filtert Custom Integrations gegen brands.home-assistant.io/domains.json, und
seit HA 2026.3 nimmt das Brands-Repo keine Custom Integrations mehr auf. Die
Domain smgw_han kann dort also gar nicht auftauchen, das Badge zeigte nur
"no result". Siehe home-assistant/analytics.home-assistant.io#1094 — wenn das
behoben ist, reicht es, die Kommentarzeichen zu entfernen.

[![Aktive Installationen laut Home Assistant Analytics](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fanalytics.home-assistant.io%2Fcustom_integrations.json&query=%24.smgw_han.total&label=aktive%20Installationen&color=41BDF5&logo=home-assistant&logoColor=white&cacheSeconds=21600)](https://analytics.home-assistant.io/custom_integrations)
-->

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TRON4R&repository=ha-ppc-smgw-han)

**Home Assistant Custom Integration zum Abruf __geeichter Tagesendwerte__ von PPC Smart Meter Gateways über die HAN-Schnittstelle.**

<a href="README.en.md">English version</a>

<br clear="left">

## Was macht diese Integration?

Die Integration verbindet sich einmal täglich automatisch mit dem PPC SMGW und ruft die offiziellen, eichrechtskonformen Tagesendwerte vom Zählerstand-Endpunkt ab. Sie liefert:

- **Tagesverbrauch (gesamt)** - gesamter Stromverbrauch des Vortags
- **Tagesverbrauch pro Tarifzone** - mit **frei konfigurierbaren Tarifzonen** (seit v3.0.0): vom Einheitstarif mit nur einem Preis über einfache Zwei-Zonen-Tarife wie Octopus Go (Standard: 00:00–04:59 / 05:00–23:59) bis zu Tarifen mit mehreren Zeitfenstern pro Zone wie Octopus Heat
- **Tageseinspeisung (gesamt)** - gesamte Netzeinspeisung des Vortags
- **Energie-Dashboard-kompatibel** - alle Sensoren lassen sich direkt im Home Assistant Energie-Dashboard verwenden
- **Separater Datenexport für beliebige Zeiträume** - auf Abruf und unabhängig von den Sensoren: Die Daten kommen direkt aus dem Speicher des SMGW (je nach Gerät 15–24 Monate Historie, also auch aus der Zeit **vor** der Installation der Integration) — bequem aus der Home-Assistant-Oberfläche, ohne umständliches manuelles Einloggen am SMGW-Webinterface. Ausgabe als CSV, Excel oder **signiertes CMS-Original**. Siehe [Datenexport für beliebige Zeiträume](https://github.com/TRON4R/ha-ppc-smgw-han#-datenexport-f%C3%BCr-beliebige-zeitr%C3%A4ume)
- **Export der SMGW-Logdaten** - die Meldungen aus dem Menüpunkt „Logs" des SMGW (Anmeldungen, Datenübermittlungen an Marktteilnehmer, Neustarts, Störungen) für einen frei wählbaren Zeitraum, auch über das 1000-Einträge-Limit des SMGW hinweg. Ausgabe als lesbare CSV- und Excel-Datei und als **signiertes CMS-Original**. Siehe [SMGW-Logdaten exportieren](https://github.com/TRON4R/ha-ppc-smgw-han#-smgw-logdaten-exportieren)

## Unterschied zu anderen SMGW-Integrationen

Eine andere SMGW-Integration fragt aktuelle Zählerstände z.B. in festen 10-Minuten-Intervallen ab. Einige Nutzer berichten, dass sie deswegen von ihrem SMGW ausgesperrt wurden, weil die Abfragehäufigkeit als zu hoch eingestuft wurde. Diese Integration verfolgt einen anderen Ansatz:

- **Normalerweise ein Abruf pro Tag und Auswertung** (5 HTTP-Requests: Login, drei Abfragen, Logout) zu einer konfigurierbaren Uhrzeit. Scheitert er, versucht es die Integration nach 15, 30 und 60 Minuten erneut, danach alle 2 Stunden bis zum nächsten regulären Abruf, im ungünstigsten Fall also bis zu 15-mal an einem Tag. Abgelehnte Zugangsdaten werden nie wiederholt. Selbst dieser ungünstigste Fall ist ein Bruchteil der 144 Anmeldungen, die eine Abfrage alle 10 Minuten erzeugt, das Risiko einer Sperre ist also deutlich geringer.
- **Kein volllaufendes SMGW-Log** - jede Abfrage ist eine Anmeldung am SMGW, und jede Anmeldung schreibt einen Eintrag in dein Logbuch. Schon bei Abfragen im 15-Minuten-Takt sind das 96 Einträge pro Tag; nach gut zehn Tagen liegen über 1000 Einträge im Log. Wichtige Meldungen wie Störungen oder fehlgeschlagene Datenübermittlungen gehen darin unter. Außerdem ist das Log ein Ringspeicher: Laut BSI-Vorgabe bleiben Einträge mindestens 15 Monate erhalten, läuft der Speicher aber voll, überschreibt das SMGW die ältesten Einträge früher. Und sein eigener Log-Export verweigert Zeiträume mit mehr als 1000 Einträgen (ebenfalls eine BSI-Vorgabe). Diese Integration meldet sich hingegen im Normalfall nur einmal pro Nacht und Auswertung an, dazu einmal pro Export.
- **Geeichte Werte** vom Zählerstand-Endpunkt des SMGW (keine Live-Momentaufnahmen)
- **Exakte Tarifaufteilung** anhand der sekundengenauen Zählerstände an den konfigurierten Tarif-Umschaltpunkten
- **Keine Timing-Probleme** - die Werte basieren auf den offiziellen Tagesgrenzen des SMGW, nicht auf der lokalen Uhrzeit des „Home Assistant"-Servers
- **Mehrere Zähler und SMGWs parallel** - die Integration unterstützt sowohl mehrere SMGWs als auch mehrere Zähler an einem SMGW (Modul-2-Konstellationen, getrennte Logins für Verbrauch und Einspeisung). Details unter [Mehrere SMGWs / mehrere Zugänge](https://github.com/TRON4R/ha-ppc-smgw-han#mehrere-smgws--mehrere-zug%C3%A4nge).
- **Export der zertifizierten CMS-Dateien** - die Integration erlaubt den Export von rechtssicheren CMS-Dateien im zertifizierten Original direkt aus dem SMGW (z.B. für den Nachweis von Rechnungsfehlern durch den Stromlieferanten) sowie die Erzeugung von CSV- und Excel-Dateien für die Weiterverarbeitung der Verbrauchs- und Einspeisedaten. Details unter [Datenexport für beliebige Zeiträume](https://github.com/TRON4R/ha-ppc-smgw-han#-datenexport-f%C3%BCr-beliebige-zeitr%C3%A4ume).

## Voraussetzungen

- PPC Smart Meter Gateway mit aktivierter HAN-Schnittstelle
- HAN-Zugangsdaten (Benutzername + Passwort) vom Messstellenbetreiber (MSB)
- Der "Home Assistant"-Server und das SMGW müssen sich IP-technisch gegenseitig "sehen" können.

> [!TIP]
> **EINE EINFACHE LÖSUNG FÜR DAS SMGW IP-ROUTING-PROBLEM**   
> _(Home Assistant und SMGW im selben IP-Bereich erreichbar machen)_: 
>
> Das SMGW ist in der Regel unveränderbar auf `192.168.100.100` konfiguriert, Home Assistant läuft meist auf einer lokalen IP wie z.B. `192.168.2.x` o.ä.
> Wie du deinem HA-Server ganz einfach eine zweite IP im `192.168.100.x`-Netz gibst und damit die Verbindung herstellst, erklärt die
> [Netzwerk-Einrichtungsanleitung](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/network-setup.md).

## Installation

### Marketplace (empfohlen)

Die Integration ist im Store von Home Assistant gelistet. Seit Home Assistant 2026.11 ist dieser Store als **Marketplace** fest eingebaut, vorher war er die eigene Integration HACS.

1. In Home Assistant in der linken Seitenleiste **Marketplace** öffnen
2. Im Reiter **„Durchstöbern"** nach `PPC SMGW HAN` suchen, den Eintrag **PPC SMGW HAN Daily Import** öffnen und **„Installieren"** klicken
3. Home Assistant neu starten

Noch schneller geht es über den Button **„Open your Home Assistant instance…"** oben: Er öffnet den Eintrag direkt in deinem Marketplace.

> Mit Home Assistant vor 2026.11: in der Seitenleiste **HACS** öffnen, nach `PPC SMGW HAN` suchen, den Eintrag öffnen und unten rechts <kbd>HERUNTERLADEN</kbd> klicken. Der Button oben funktioniert dort genauso.

### Manuell

1. `custom_components/smgw_han/` in das `custom_components/`-Verzeichnis von Home Assistant kopieren
2. Home Assistant neu starten

### Beta-Versionen ausprobieren

Falls eine Vorab-Version (Pre-Release) verfügbar ist und du sie testen möchtest:

1. **Marketplace** öffnen und den Eintrag **PPC SMGW HAN Daily Import** anklicken
2. Drei-Punkte-Menü oben rechts → **„Andere Version installieren"**
3. Im Feld **„Version"** die gewünschte Version auswählen; Vorab-Versionen sind dort als **„Vorabversion"** gekennzeichnet
4. Den Dialog unten rechts bestätigen
5. Home Assistant neu starten

> Mit Home Assistant vor 2026.11 in **HACS**: Drei-Punkte-Menü → **„Erneut herunterladen"** → **„Benötigst du eine andere Version?"** aufklappen → im Dropdown **„Release"** die Version wählen (oranges `pre-release`-Label) → **„Herunterladen"** → Home Assistant neu starten.

Die Bestandskonfiguration bleibt unverändert — alle Entitäten und die Energy-Dashboard-Historie bleiben erhalten.

## Konfiguration

1. Einstellungen → Geräte & Dienste → Integration hinzufügen
2. Nach „PPC SMGW HAN" suchen
3. **Tarif auswählen** – es erscheinen fünf Schaltflächen:

   | Auswahl | Vorbelegte Umschaltzeiten |
   |---|---|
   | **Octopus Go / Intelligent Octopus Go** | `00:00 Go`, `05:00 Standard` |
   | **Octopus Heat** | `00:00 Standard`, `02:00 Niedrig`, `06:00 Standard`, `12:00 Niedrig`, `16:00 Standard`, `18:00 Hoch`, `21:00 Standard` |
   | **Einheitstarif** | `00:00 Standard` |
   | **HT/NT mit abweichendem Wochenende** (Beispielzeiten) | Mo–Fr `00:00 NT`, `06:00 HT`, `22:00 NT`; Sa `00:00 NT`, `06:00 HT`, `13:00 NT`; So `00:00 NT` – die Zeiten sind nur ein Beispiel, bitte an deinen Tarif anpassen |
   | **Eigene Zeiten eingeben** | `00:00 Zeitfenster 1`, `05:00 Zeitfenster 2` |

   Die Auswahl **füllt die Zeiten im nächsten Schritt nur vor** – du siehst sie dort und kannst sie beliebig ändern; gespeichert wird nichts ungefragt. Bei Octopus Heat ergeben die sieben Umschaltpunkte drei Sensoren („Standard", „Niedrig", „Hoch"), weil gleichnamige Fenster zusammengezählt werden; das Standard-Fenster 21:00–02:00 läuft über Mitternacht und erscheint deshalb als erster und letzter Eintrag. Beim Einheitstarif gibt es nur diese eine Zone: „Tagesverbrauch Standard" zeigt dann denselben Wert wie „Tagesverbrauch gesamt", und die Tarifwechsel-Sensoren entfallen.

   > [!NOTE]
   > Octopus-Zeiten Stand 07/2026. Tarifzeiten können sich ändern und je nach Vertrag abweichen – bitte kurz mit deinem Vertrag abgleichen.

4. Eingeben:
   - **URL**: URL der SMGW HAN-Schnittstelle (Standard: `https://192.168.100.100/cgi-bin/hanservice.cgi`)
   - **Benutzername** und **Passwort**: HAN-Zugangsdaten
   - **Tarifzonen (Umschaltpunkte)**: ein Eintrag pro Umschaltpunkt im Format `HH:MM Zonenname`, beginnend mit `00:00`; der letzte Eintrag gilt bis Mitternacht. Für **Octopus Go/Intelligent Octopus Go**, **Octopus Heat** und den **Einheitstarif** gibt es fertige Vorlagen (siehe oben) — du kannst die Zeiten aber jederzeit frei eingeben oder anpassen. Gleiche Zonennamen werden zu **einem** gemeinsamen Sensor summiert — so lassen sich auch Tarife mit mehreren Zeitfenstern pro Zone abbilden. Möchtest du stattdessen **jedes Zeitfenster einzeln erfassen** — auch wenn es beim Stromanbieter denselben Namen und Arbeitspreis trägt —, vergib einfach unterschiedliche Namen (z. B. `Standard1`/`Standard2` oder `Niedrig-Nacht`/`Niedrig-Mittag`): dann bekommt jedes Fenster seinen eigenen Sensor. Die Umschaltzeiten müssen auf dem 15-Minuten-Messraster des SMGW liegen (Minuten `00`, `15`, `30` oder `45`) — andere Uhrzeiten werden direkt bei der Eingabe mit einer Fehlermeldung abgelehnt, es wird nichts automatisch gerundet
   - **Abrufzeit**: Uhrzeit des täglichen Datenabrufs (Standard: 00:15)
   - **Gerätename** (optional, siehe nächster Abschnitt)

> [!NOTE]
> **Update von v2.x:** Bestehende Einträge werden beim ersten Start automatisch auf das Tarifzonen-Modell migriert, d.h. die vorhandenen Entitäten, Namen und die Energy-Dashboard-Historie bleiben erhalten. Die Migration ist **einmalig** (ein Downgrade auf eine Version vor 3.0.0 erfordert ein Backup oder das Neuanlegen des Eintrags).

## Andere Zonen für Samstag, Sonntag und Feiertage

Manche Tarife (z. B. HT/NT) schalten am Wochenende anders als werktags. Dafür gibt es im Formular das Kontrollkästchen **„Abweichende Zeiten für Samstag, Sonntag und Feiertage"**. Ist es aktiviert, öffnet sich nach dem Formular ein **eigener Schritt** mit **Samstags-Zonen**, **Sonntags-Zonen** (gleiches Format wie die Tarifzonen) und der Feiertags-Auswahl. Das Hauptfeld „Tarifzonen" gilt dann für **Montag bis Freitag**. Bleibt ein Feld leer, gelten an diesem Tag die Mo–Fr-Zonen – bestehende Einrichtungen ändern sich also nicht. Ein einzelner Eintrag (z. B. nur `00:00 NT`) bedeutet „der ganze Tag ist diese eine Zone".

Die **Feiertags-Auswahl** hat drei Arten: **Aus** (Standard – ein Feiertag zählt wie der jeweilige Wochentag), **Bundeseinheitlich** (nur die Feiertage, die in allen Ländern gelten: Neujahr, Karfreitag, Ostermontag, Tag der Arbeit, Christi Himmelfahrt, Pfingstmontag, Tag der Deutschen Einheit, 1./2. Weihnachtsfeiertag) oder ein **Bundesland** (dessen Feiertage inklusive der landesspezifischen, z. B. Fronleichnam; bei Bayern zählt auch Mariä Himmelfahrt am 15.8., und zwar für ganz Bayern, obwohl sie gesetzlich nur in Gemeinden mit überwiegend katholischer Bevölkerung gilt; nur örtlich geltende Feiertage wie das Augsburger Friedensfest sind nicht dabei). An diesen Tagen gelten die Sonntags-Zonen – auch wenn der Feiertag auf einen Samstag fällt –, deshalb braucht jede Auswahl außer „Aus“ Sonntags-Zonen. Die Feiertage kommen aus der Python-Bibliothek `holidays`, das Blatt „Definition“ des Excel-Exports nennt die im Zeitraum betroffenen Tage.

Alle Tage füllen dieselben Sensoren – **nach Zonenname**: Eine Zone, die an einem Tag gar nicht vorkommt (z. B. HT an einem Sonntag), zeigt dort 0 kWh, im Sensor wie im Excel-Export. Gleiche Namen in allen Listen sind also wichtig. Die Sensoren „Zählerstand Verbrauch Tarifwechsel N“ zählen die Umschaltungen des jeweiligen Tages: N steht also nicht an jedem Tag für dieselbe Uhrzeit, und an Tagen mit weniger Umschaltungen haben sie keinen Wert. Der Excel-Export enthält pro Umschaltzeit, die in irgendeiner Liste vorkommt, eine eigene „Bezug"-Spalte und dokumentiert die abweichenden Zonen im Blatt „Definition".

> [!WARNING]
> Zonennamen, die nur samstags oder sonntags vorkommen, bekommen einen eigenen Sensor, den neue Namen bei Montag bis Freitag nicht verschieben. Kommt aber ein weiterer Name hinzu, der nur samstags oder sonntags vorkommt, können sich diese Sensoren untereinander verschieben, und ihre Statistik wird vermischt. Wird ein solcher Name später auch von Montag bis Freitag verwendet, läuft er auf einem neuen Sensor weiter, ohne die bisherige Historie.

> [!NOTE]
> Samstags-/Sonntags-Zonen und Feiertags-Auswahl sind **datiert**: Bei der geplanten Umschaltung (nächster Abschnitt) werden sie zusammen mit den Mo–Fr-Zonen für das Gültig-ab-Datum festgelegt; frühere Tage behalten ihre damaligen Regeln. Änderst du sie stattdessen unter „Konfigurieren“, gilt das wie bei den Mo–Fr-Zonen ohne geplante Umschaltung auch rückwirkend für spätere Exporte älterer Tage. Ob dein Netzbetreiber Feiertage tatsächlich wie Sonntage abrechnet, steht in seinem Preisblatt – die Auswahl bildet nur die Aufteilung in der Integration ab.

## Tarifzonen-Umschaltung vorab planen

Tarifzeiten ändern sich zu einem Stichtag, der lange vorher feststeht: Netzbetreiber veröffentlichen ihre Modul-3-Zeitfenster für das Folgejahr im Herbst, und ein Wechsel des Stromanbieters oder Tarifs fällt meist mitten ins Jahr. Für beides kannst du das neue Schema vorab hinterlegen: **Integration → Konfigurieren → „Tarifzonen-Umschaltung planen"**. Dort gibst du das Datum an, ab dem das neue Schema gilt, und die neuen Umschaltpunkte. Das Datumsfeld ist mit dem nächsten 1. Januar vorbelegt (der häufigste Fall), du kannst aber jedes künftige Datum eintragen — etwa den Tag, an dem dein neuer Stromtarif startet. Die Zonenliste ist mit den aktuell aktiven Zonen vorbelegt, meist sind also nur einzelne Zeiten zu korrigieren.

Umgeschaltet wird automatisch um 00:00 Uhr des Stichtags. Solange das Datum noch in der Zukunft liegt, ändert sich nichts: keine neuen Sensoren, kein erneuter Abruf, keine Änderung an bereits erfassten Werten. Eine geplante Umschaltung kannst du im selben Dialog jederzeit ansehen, korrigieren oder wieder verwerfen.

**Warum das mehr ist als ein Timer:** Die Integration merkt sich *beide* Schemata und teilt jeden Tag nach dem Schema auf, das an diesem Tag galt. Das ist entscheidend, denn der nächtliche Abruf am Stichtag holt noch den **Vortag** — und der muss nach den alten Zeitfenstern aufgeteilt werden. Würdest du die Zonen stattdessen am Stichtag selbst von Hand ändern, bekäme der Vortag die neuen Zeitfenster, und jeder spätere Datenexport würde auch alle älteren Tage rückwirkend nach dem neuen Schema aufteilen. Mit einer geplanten Umschaltung bleibt beides korrekt, auch im Excel-Export: Ein Zeitraum, der über den Stichtag hinweggeht, wird tageweise richtig aufgeteilt und im Blatt „Definition" mit beiden Schemata dokumentiert.

> **Zonennamen möglichst beibehalten:** Bleiben die Namen gleich (z. B. weiterhin `NT`/`ST`/`HT`) und ändern sich nur die Uhrzeiten, läuft die Historie jedes Sensors als eine durchgehende Reihe weiter. Benennst du eine Zone um oder änderst die Reihenfolge, entsteht dagegen **kein** neuer Sensor: Home Assistant erkennt die Sensoren an ihrer Position in der Liste, nicht am Namen. Der Sensor an dieser Position läuft unter dem neuen Namen weiter, seine Statistik mischt dann alte und neue Zone.

## Mehrere SMGWs / mehrere Zugänge

Seit Version 2.0 kann die Integration beliebig viele SMGW-Instanzen parallel verwalten. Klicke einfach erneut auf „Integration hinzufügen" und lege einen weiteren Zugang an. Jeder Eintrag bekommt einen eigenen Satz Entitäten und ein eigenes Gerät im Geräte-Register.

Typische Anwendungsfälle:

- **Zwei physische Zähler an *einem* SMGW** (z.B. Modul-2-Konstellation mit Bezugs- und separatem Erzeugungszähler am selben SMGW): Beim Anlegen eines neuen Eintrags erkennt die Integration nach dem Login automatisch, dass der SMGW mehrere Zähler im Dropdown anbietet, und blendet einen zusätzlichen Schritt ein, in dem du auswählst, welcher dieser Zähler dem Eintrag zugeordnet werden soll. Für den zweiten Zähler legst du danach einfach einen weiteren Eintrag mit denselben Zugangsdaten an und wählst dort den anderen Zähler.
- **Zwei getrennte SMGWs** (z.B. zwei Häuser oder unabhängige Messstellen): Jeder SMGW wird mit seinen eigenen Zugangsdaten und ggf. eigener IP-Adresse als separater Eintrag angelegt.
- **Ein SMGW, zwei Logins**: Manche Messstellenbetreiber vergeben separate HAN-Zugangsdaten für die Verbrauchsabfrage (OBIS 1.8.0) und die Einspeiseabfrage (OBIS 2.8.0). Beide Logins können als zwei unabhängige Einträge gegen denselben SMGW konfiguriert werden. In diesem Fall solltest du das optionale Feld **Gerätename** nutzen und sprechende Namen wie „SMGW Verbrauch" und „SMGW Einspeisung" vergeben, damit sich die beiden Geräte in Home Assistant unterscheiden lassen.
- **Ein Zähler, zwei Tarifraster**: Derselbe Zähler lässt sich mehrfach anlegen, wenn du ihn nach *verschiedenen* Zeitfenstern auswerten willst — etwa einmal nach den Tarifzeiten deines Stromlieferanten und einmal nach den Zeitfenstern deines Netzbetreibers (§ 14a EnWG, Modul 3). Die Trennung in zwei Geräte ist bewusst so gewählt: Du kannst jede Abrechnung einzeln gegen genau das Raster prüfen, nach dem sie berechnet wurde, und beide Raster ändern sich unabhängig voneinander — Netzentgelt-Zeitfenster meist zum Jahreswechsel, Stromtarife oft unterjährig. Jedes Gerät hat deshalb seine eigenen Einstellungen, seinen eigenen Zeitplan und seine eigene Abrufzeit. Legst du einen bereits eingerichteten Zähler erneut an, fragt die Integration nach, ob du wirklich eine zweite Auswertung möchtest, und übernimmt dort auch gleich den Gerätenamen. Beide Einträge lesen dasselbe Gateway und liefern denselben Gesamtverbrauch — nur die Aufteilung auf die Tarifzonen unterscheidet sich, sodass du jede Abrechnung gegen ihr eigenes Zeitraster prüfen kannst. **Wichtig:** Nimm nur *eines* der Geräte ins Energie-Dashboard auf, sonst wird derselbe Verbrauch doppelt gezählt.

Das Feld **Gerätename** bleibt leer, wenn du nur einen einzelnen SMGW konfigurierst oder wenn die SMGWs ohnehin unterschiedliche physische Zähler abfragen — dann genügt der Standardname „PPC SMGW", den Home Assistant bei mehreren gleichnamigen Geräten automatisch durchnummeriert.

### Verhalten beim Zählertausch

Wenn der Messstellenbetreiber den physischen Zähler im Keller tauscht, kannst du die Zugangsdaten einfach über den Optionen-Dialog des bestehenden Eintrags aktualisieren — Entitäten und Statistik-Historie bleiben unverändert erhalten. Auch ohne neue Zugangsdaten genügt ein Speichern unter **Zahnrad „Konfigurieren" → „Einstellungen ändern"**: Die Integration erkennt den neuen Zähler und übernimmt seine Nummer. Hast du denselben Zähler zusätzlich als zweite Auswertung angelegt (siehe oben), reicht das in einem der Einträge — alle Auswertungen desselben Zählers mit demselben Login wechseln gemeinsam auf den neuen Zähler. Auch wenn du den Eintrag stattdessen löschst und neu anlegst, bekommt der neue Eintrag dieselbe interne Nummer wie der vorherige (z.B. wieder „smgw_meter1"), sodass die Long-Term-Statistik im Energie-Dashboard nahtlos weitergeführt wird.

## Sensoren

| Sensor | Beschreibung | Device Class | State Class |
|---|---|---|---|
| Tagesverbrauch gesamt | Gesamtverbrauch des Vortags | `energy` | `total` |
| Tagesverbrauch *{Zonenname}* | Verbrauch pro konfigurierter Tarifzone (ein Sensor je Zonenname; Segmente mit gleichem Namen werden summiert) | `energy` | `total` |
| Tageseinspeisung gesamt | Gesamteinspeisung des Vortags | `energy` | `total` |
| Zählerstand Verbrauch Endstand Vortag | Absoluter Zählerstand am Ende des Vortags (Mitternacht) | `energy` | `total_increasing` |
| Zählerstand Verbrauch Tarifwechsel *N* | Absoluter Zählerstand an jedem inneren Umschaltpunkt (ein Sensor je Umschaltpunkt) | `energy` | `total_increasing` |
| Zählerstand Einspeisung Endstand Vortag | Absoluter Einspeise-Zählerstand am Ende des Vortags (Mitternacht) | `energy` | `total_increasing` |
| Tagesdatum | Datum der zuletzt abgerufenen Daten | `date` | — |
| Zählernummer | Nummer des ausgelesenen Zählers (Diagnose); ihr Verlauf zeigt einen Zählertausch | — | — |

Auf der **Geräteseite** stehen die Seriennummer des Gateways (die SMGW-ID, z. B. `EPPC**********`) und seine Firmware. Die SMGW-ID zeigt das Gateway auf keiner Seite seiner Weboberfläche, sie steht nur in der Signatur seiner Exporte. Die Integration liest sie deshalb beim ersten nächtlichen Abruf nach einem Start von Home Assistant mit einem kurzen Export über 15 Minuten aus (in derselben Sitzung, ohne zusätzliche Anmeldung) und frischt sie bei jedem Export auf. Bis dahin bleibt das Feld leer.

**Fehlende Zählerstände:** Hat das SMGW einen Zählerstand nicht aufgezeichnet, den die Sensoren brauchen, interpoliert ihn die Integration aus den Werten davor und danach, sofern höchstens 7 Zählerstände in Folge fehlen. Eine Benachrichtigung nennt den berechneten Wert, und die betroffenen Sensoren tragen das Attribut `interpolated_readings`. Bei größeren Lücken bleiben nur die Sensoren „Unbekannt", die den fehlenden Zählerstand brauchen. Mehr dazu in der FAQ unter [S10](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/faq.md#s10).

## 📤 Datenexport für beliebige Zeiträume

Die Zählerdaten lassen sich für einen **frei wählbaren Zeitraum** direkt aus Home Assistant abrufen — ohne Umweg über das SMGW-Webinterface. Ausgabe als **CSV**, **Excel** und/oder als **signiertes CMS-Original**.

**Drei Wege – vom einfachsten zum flexibelsten** (Details jeweils unten):

- 🛠️ **Am einfachsten – über die Integration:** Beim SMGW-Gerät auf das **Zahnrad „Konfigurieren"** → **„SMGW-Zählerdaten für einen wählbaren Zeitraum exportieren"**. Geführtes Formular, keine Vorkenntnisse und keine Helfer erforderlich.
- 📊 **Ein-Klick, nur Vorgaben – Dashboard-Kachel:** Buttons für „Gestern", „Letzter Monat" usw.
- ⚙️ **Volle Kontrolle – Entwicklerwerkzeuge → Aktionen:** beliebige Parameter, Antwort inkl. Download-Links direkt sichtbar.

Technisch dahinter stehen **zwei Aktionen/Dienste**:

- **`smgw_han.export_readings`** — eigener Zeitraum über `from_datetime` / `to_datetime`.
- **`smgw_han.export_period`** — fertige **Zeitraum-Vorgabe** (`Gestern`, `Letzte 7 Tage`, `Letzte 30 Tage`, `Aktueller Monat`, `Letzter Monat`); `from`/`to` inkl. korrektem Tagesabschluss werden automatisch berechnet.

Beide liefern dasselbe Ergebnis: eine Antwort-Variable mit `readings` + `daily_summary`, bei gesetzten Datei-Schaltern zusätzlich `files` mit Download-Links. `readings` enthält nur, was das SMGW aufgezeichnet hat; interpolierte Zählerstände stehen in `daily_summary` beim jeweiligen Tag unter `interpolated`. `parts` nennt die Zahl der Teilabrufe mit Daten, `parts_without_data` die Teile am Anfang, für die das SMGW keine Daten geliefert hat (siehe unten).

**Lange Zeiträume** holt die Integration in Teilen zu höchstens drei Monaten, mit kurzen Pausen dazwischen. Ein SMGW hat einen Jahresexport am Stück mit einem Fehler abgelehnt, Abrufe bis drei Monate liefen dagegen zuverlässig. Geschnitten wird alle drei Monate am Monatstag des Beginns, ein Jahr ab dem 01.01. ergibt also genau die vier Quartale. Für dich ändert sich dabei wenig:

- **CSV und Excel** enthalten den ganzen Zeitraum in je einer Datei. Das Blatt „Definition" der Excel-Datei nennt die Teilabrufe.
- **Die signierten CMS-Originale** liegen einzeln in einer **ZIP-Datei**, denn signierte Dateien lassen sich nicht zusammenfügen, ohne die Signatur zu zerstören.
- **Liefert das SMGW für den Anfang des Zeitraums keine Daten**, meist weil es jünger ist als der Zeitraum oder ältere Werte schon gelöscht hat, beginnt der Export beim ersten gelieferten Wert und sagt dir das.
- **Fehlt mitten im Zeitraum ein Teil** oder scheitert ein Teilabruf, bricht der Export ab und nennt den Teil. Eine zusammengeführte Datei mit einer unbemerkten Lücke gibt es nicht.
- **Ein Jahr dauert einige Minuten.** Der Dialog zeigt den Fortschritt als Ring. Antwortet das SMGW auf einen Abruf zwei Minuten lang nicht, bricht der Export mit einer eigenen Meldung ab.

---

### Weg 1: Über die Integration („Konfigurieren") – am einfachsten

Ganz ohne Entwicklerwerkzeuge, Helfer oder Dashboard: **Einstellungen → Geräte & Dienste → dein SMGW → Zahnrad „Konfigurieren"** → Menüpunkt **„SMGW-Zählerdaten für einen wählbaren Zeitraum exportieren"**. Dort wählst du einen Zeitraum (Vorgabe), bestätigst bzw. änderst im nächsten Schritt die **vorausgefüllten** Von/Bis-Felder, und nach dem Export erscheinen die Download-Links direkt im Abschluss-Schritt **und** als Benachrichtigung 🔔. Die normale Erst-Einrichtung bleibt davon unberührt.

### Weg 2: Über eine Dashboard-Kachel (Schnellwahl)

Eine fertige Kachel mit Buttons für die Zeitraum-Vorgaben liegt unter [`dashboard/datenexport.yaml`](dashboard/datenexport.yaml). Sie ruft ein kleines Skript auf, das nach dem Export eine **Benachrichtigung mit anklickbaren Links** zeigt.

**a) Skript anlegen** (Einstellungen → Automationen & Szenen → Skripte → „in YAML bearbeiten") — ergibt die Entity-ID `script.smgw_export_mit_benachrichtigung`:

```yaml
alias: SMGW Export mit Benachrichtigung
fields:
  period:
    selector:
      select:
        options: [yesterday, last_7_days, last_30_days, current_month, last_month]
sequence:
  - action: smgw_han.export_period
    data:
      # device_id entfällt bei nur einem SMGW (wird automatisch erkannt).
      # Mehrere SMGWs? Hier device_id: <deine-device-id> ergänzen.
      period: "{{ period | default('last_month') }}"
      download_cms: true
      write_csv: true
      write_xlsx: true
    response_variable: result
  - action: persistent_notification.create
    data:
      title: SMGW Export
      message: >-
        {{ result.reading_count }} Werte, {{ result.daily_summary | count }} Tage.
        {% set f = result.files | default({}) %}
        {% if f.cms %}[CMS]({{ f.cms }}) · {% endif %}
        {% if f.csv %}[CSV]({{ f.csv }}) · {% endif %}
        {% if f.xlsx %}[Excel]({{ f.xlsx }}){% endif %}
```

**b) Kachel einbinden:** Dashboard → Kachel hinzufügen → Manuelle Karte → YAML aus [`dashboard/datenexport.yaml`](dashboard/datenexport.yaml) einfügen. **Bei nur einem SMGW ist nichts weiter zu tun** — das Gerät wird automatisch erkannt. Ein Klick auf z.B. „Letzter Monat" erzeugt den Export und zeigt die Links als Benachrichtigung.

> **Mehrere SMGWs?** Dann im Skript bzw. an jedem Kachel-Button unter `data:` eine Zeile `device_id: <deine-device-id>` ergänzen. Die `device_id` zeigt die Diagnose-Entität **„Geräte-ID"** am jeweiligen SMGW-Gerät (ihr Status ist die device_id zum Kopieren).

### Weg 3: Über die Entwicklerwerkzeuge → Aktionen (volle Kontrolle)

In **Entwicklerwerkzeuge → Aktionen** lassen sich beide Dienste mit beliebigen Parametern aufrufen; die Antwort (inkl. Download-Links) wird direkt angezeigt. Parameter:

| Feld | Aktion | Beschreibung |
|---|---|---|
| `device_id` | beide | Das abzufragende SMGW-Gerät (bei nur einem SMGW optional) |
| `from_datetime` / `to_datetime` | `export_readings` | Beginn/Ende des Zeitraums (Datum + Uhrzeit) |
| `period` | `export_period` | Fertiger Zeitraum (Dropdown) |
| `download_cms` | beide | Speichert zusätzlich das signierte **CMS-Original** (fälschungssicher, wie der „Exportieren"-Button im Webinterface) |
| `write_csv` | beide | Speichert zusätzlich die Rohdaten als **CSV** (semikolongetrennt, Excel-freundlich) |
| `write_xlsx` | beide | Speichert zusätzlich eine **Excel-Mappe** (Rohdaten, Tagesendwerte, Tarifzonen; das Blatt „Definition“ nennt Zähler, Gateway, Firmware und unter „Datenstand“, ob Zählerstände fehlen oder interpoliert wurden) |

> **Tipp:** „Letzter Monat" (in `export_period`) liefert automatisch den **vollständigen** Vormonat inklusive des Abschluss-Zählerstands am Monatsersten 00:00 — der Wert, den man bei manueller Eingabe leicht vergisst. Bei `export_readings` daran denken: für den Tagesabschluss des letzten Tages das `to` auf **00:15 des Folgetags** setzen.

**Aufruf-Beispiele (zum Einbau in ein Skript oder eine Automation):**

```yaml
# Eigener Zeitraum
action: smgw_han.export_readings
data:
  device_id: <deine Geräte-ID>   # bei nur einem SMGW weglassen
  from_datetime: "2026-05-01 00:00:00"
  to_datetime: "2026-06-01 00:15:00"
  write_csv: true
  write_xlsx: true
  download_cms: true
response_variable: smgw_export
```

```yaml
# Fertige Vorgabe (kein Datums-Raten)
action: smgw_han.export_period
data:
  period: last_month
  write_csv: true
  write_xlsx: true
  download_cms: true
response_variable: smgw_export
```

Damit die Links **anklickbar** werden, die Antwort in einem Folgeschritt nutzen — z.B. mit dem Benachrichtigungs-Skript aus Weg 2.

> [!CAUTION]
> **Wichtige Hinweise**
>
> - **SMGW schonen:** Jeder Aufruf öffnet eine echte SMGW-Sitzung. Den Dienst **nicht in Schleifen** aufrufen — das SMGW erlaubt nur eine aktive Sitzung und kann bei Überlastung kurzzeitig sperren. Der nächtliche Abruf und ein manueller Export blockieren sich gegenseitig automatisch (kein Konflikt), laufen aber nacheinander.
> - **Download-Links gelten eine Stunde:** Die Dateien landen unter `config/smgw_han_exports/<zufallscode>/`, außerhalb des öffentlichen Ordners `www/`. Herunterladen lassen sie sich nur über die Links aus Abschluss-Schritt und Benachrichtigung: Home Assistant signiert sie, und sie funktionieren **eine Stunde lang** — ein Neustart von Home Assistant beendet sie vorzeitig. Danach den Export einfach neu anstoßen. Abgelaufene Exporte löscht die Integration einmal täglich nach dem nächtlichen Abruf selbst.

## 📜 SMGW-Logdaten exportieren

Das SMGW führt ein Logbuch (Menüpunkt „Logs" im Webinterface): jede Anmeldung, jede Übermittlung von Messwerten an einen Marktteilnehmer, Neustarts, Zeitsynchronisation und Störungen. Über das Webinterface ist das mühsam: Die Anzeige blättert in Seiten zu 100 Einträgen, und der Export bricht ab, sobald ein Zeitraum mehr als 1000 Einträge enthält (dann kommt die Meldung „Die Abfrage liefert [Zahl] Datensätze zurück. Es sind nur 1000 erlaubt."). Dann bleibt nur, den Zeitraum von Hand so lange zu verkleinern, bis es passt.

Die Integration nimmt dir das ab: **Einstellungen → Geräte & Dienste → dein SMGW → Zahnrad „Konfigurieren"** → **„SMGW-Logdaten für einen wählbaren Zeitraum exportieren"**. Zeitraum wählen, Dateien wählen, Zeitraum bestätigen. Meldet das SMGW zu viele Einträge, teilt die Integration den Zeitraum selbstständig auf und holt alle Teile weiterhin in derselben Sitzung ab. Am Ende werden alle Dateien mit höchstens 3 Download-Links bereitgestellt, sowohl im Abschluss-Schritt als auch in der Benachrichtigung:

- **CMS** – das signierte Original des SMGW. Musste aufgeteilt werden, liegen alle Teile unverändert in **einer ZIP-Datei**, denn signierte Dateien lassen sich nicht zusammenfügen, ohne die Signatur zu zerstören.
- **CSV** – eine Zeile pro Eintrag: Zeitpunkt (Ortszeit und UTC), Level, Status, Meldungs-ID, laufende Nummer und ganz rechts der Meldungstext im Klartext.
- **Excel** – das Blatt **„Logbuch"** wie die CSV, mit Filter und farbig hinterlegten Warnungen (gelb) und Fehlern (rot); das Blatt **„Übersicht"** zählt die Einträge je Monat und je Meldungstyp, so fällt etwa ein Monat voller Anmeldungen sofort auf; das Blatt **„Info"** dokumentiert Gateway, Firmware, Zeitraum, Teilabrufe und die Vollständigkeitsprüfung.

**Vollständigkeitsprüfung:** Jeder Logeintrag trägt eine fortlaufende Nummer des SMGW. Nach dem Zusammenführen prüft die Integration, dass diese Nummern lückenlos sind, und für jeden zu großen Bereich, dass so viele Einträge angekommen sind, wie das SMGW dort gemeldet hat. Auffälligkeiten stehen im Abschluss-Schritt, in der Benachrichtigung und im Blatt „Info".

**Hinweise**

- Jede Anmeldung schreibt selbst einen Eintrag ins Log („Der Endbenutzer … hat sich auf dem SMGW eingeloggt") – auch der nächtliche Abruf der Integration und der Log-Export selbst.
- Das SMGW hält nur eine begrenzte Zahl an Logeinträgen vor, die der Gateway-Administrator (also der Messstellenbetreiber) festgelegt hat; ältere Einträge werden automatisch gelöscht.
- Das Fenster während des Abrufs bitte offen lassen; Schließen bricht den Abruf ab. Große Zeiträume brauchen mehrere Teilabrufe und können im Extremfall einige Minuten dauern.
- Für die Download-Links gilt dasselbe wie beim Datenexport: Sie sind signiert und gelten eine Stunde (siehe oben).

## Dashboard-Kachel: Verbrauchshistorie (täglich)

**Voraussetzung:** [ApexCharts Card](https://github.com/RomRider/apexcharts-card) (über den Marketplace bzw. HACS installierbar)

![Verbrauchshistorie SMGW täglich](dashboard/verbrauchshistorie_taeglich.png)

Die Kachel zeigt die letzten 30 Tage als gestapeltes Balkendiagramm:
- **Go** (blau): Verbrauch im vergünstigten Zeitfenster (Zeitfenster 1)
- **Standard** (pink): Verbrauch im Normalpreis-Zeitfenster (Zeitfenster 2)
- **Tooltip** (mouse-over): Einzelwerte je Tarifsegment pro Tag
- **Kopfzeile**: Verbrauch des zuletzt erfassten Tages je Segment

Jeder Balken steht bei dem Tag, an dem der Strom verbraucht wurde. Das ist nicht selbstverständlich: Die Tageswerte kommen erst nach Mitternacht in Home Assistant an, und Home Assistant verbucht sie an dem Tag, an dem sie eintreffen. Die Kachel schiebt jede Serie deshalb mit `offset: '+23h'` zurück. Warum nicht `'+1d'`: ApexCharts rechnet einen Tag als feste 24 Stunden. Am Tag der Umstellung auf die Sommerzeit, der nur 23 Stunden hat, landete der Balken damit beim Vortag. Mit `'+23h'` steht er an jedem Tag richtig, an den übrigen Tagen eine Stunde nach Mitternacht, was man nicht sieht. Übernimm das auch in eigene Karten, die mit `statistics:` arbeiten.

### Einbindung

1. [`dashboard/verbrauchshistorie_taeglich.yaml`](dashboard/verbrauchshistorie_taeglich.yaml) herunterladen
2. In Home Assistant: Dashboard → Kachel hinzufügen → Manuelle Karte
3. YAML einfügen und die Entity-IDs auf die eigenen anpassen:
   - `sensor.octopus_smgw_tagesverbrauch_zeitfenster_2` → eigene Entity-ID für Zeitfenster 2
   - `sensor.octopus_smgw_tagesverbrauch_zeitfenster_1` → eigene Entity-ID für Zeitfenster 1
   - Bei nur einer Tarifzone: einen der beiden Einträge unter `series:` komplett löschen

Die Entity-IDs findest du unter **Einstellungen → Geräte & Dienste → Entitäten**.

## Anwendungsfall

Diese Integration wurde anfangs für den **Octopus Energy (Intelligent) Go-Tarif** in Deutschland entwickelt, der einen vergünstigten Strompreis zwischen **00:00 und 04:59:59** (Go-Tarif) und einen Normalpreis von **05:00 bis 23:59:59** (Standard-Tarif) bietet. Inzwischen wurde sie erweitert, sodass sie z.B. auch den Octopus Heat Tarif abbilden kann, aber natürlich auch Tarife von anderen Stromanbietern. 

Die **Tarifzonen** sind für andere Tarife **frei konfigurierbar** — beliebig viele Umschaltpunkte pro Tag, direkt über das GUI.

Falls du eine völlig andere Tarifstruktur nutzen solltest, eröffne bitte ein [Issue](https://github.com/TRON4R/ha-ppc-smgw-han/issues) oder idealerweise gleich einen [Pull Request](https://github.com/TRON4R/ha-ppc-smgw-han/pulls), damit wir gemeinsam die Integration entsprechend erweitern können.

## Häufige Fragen (FAQ)

Antworten auf typische Fragen zur Einrichtung – etwa zur Netzwerkverbindung, zu Fehlermeldungen oder zu fehlenden Einspeisewerten – stehen in der [FAQ](https://github.com/TRON4R/ha-ppc-smgw-han/blob/main/docs/faq.md). Bitte schau dort nach, bevor du ein Issue eröffnest.

## ☕ Unterstützen

Die Integration ist kostenlos und Open Source. Wenn sie dir hilft und du Danke sagen möchtest, freue ich mich über einen Kaffee:

<a href="https://buymeacoffee.com/tronar"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me A Coffee" height="50"></a>

Auch ein ⭐ für das Repo hilft — so finden andere die Integration leichter.

## Lizenz

MIT-Lizenz — siehe [LICENSE](LICENSE) für Details.
