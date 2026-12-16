# X-Sense Home Security for Home Assistant

<p align="center">
  <img src="https://img.shields.io/github/release/Jarnsen/ha-xsense-component_test.svg?style=plastic" alt="GitHub Release">
  <img src="https://img.shields.io/github/issues/Jarnsen/ha-xsense-component_test.svg?style=plastic" alt="GitHub issues">
  <img src="https://img.shields.io/github/stars/Jarnsen/ha-xsense-component_test.svg?style=plastic" alt="GitHub Stars">
  <img src="https://img.shields.io/github/last-commit/Jarnsen/ha-xsense-component_test.svg?style=plastic" alt="GitHub Last Commit">
  <img src="https://img.shields.io/badge/docs-excellent-brightgreen.svg?style=plastic" alt="Documentation">
  <img src="https://img.shields.io/badge/HACS-Custom-blue.svg?style=plastic" alt="HACS Status">
  <img src="https://img.shields.io/badge/Home%20Assistant-%3E%3D%202025.3.0-brightgreen.svg?style=plastic" alt="Home Assistant">
  <a href="https://discord.com/invite/5phHHgGb3V"><img src="https://img.shields.io/discord/1118894710027731025.svg?style=plastic&amp;logo=discord&amp;label=Discord" alt="Discord"></a>
  <a href="https://www.youtube.com/watch?v=3CCKK-qX-YA"><img src="https://img.shields.io/badge/Watch%20on-YouTube-red.svg?style=plastic&amp;logo=youtube" alt="YouTube Video"></a>
</p>

---

<p align="center">
  <img src="assets/home-assistant-wordmark-color-on-dark.png#gh-dark-mode-only" width="640" alt="Home Assistant">
  <img src="assets/home-assistant-wordmark-color-on-light.png#gh-light-mode-only" width="640" alt="Home Assistant">
</p>


<p align="center">
  <img src="custom_components/xsense/brand/dark_logo@2x.png#gh-dark-mode-only" width="426" alt="X-Sense">
  <img src="custom_components/xsense/brand/logo@2x.png#gh-light-mode-only" width="426" alt="X-Sense">
</p>

## Continued Development / Weiterentwicklung

> [!IMPORTANT]
> Development and maintenance of this integration continue at **[Wheemer/ha-xsense](https://github.com/Wheemer/ha-xsense)**.
>
> Please use that repository for current releases, documentation, and new issue reports. Existing discussions and reports remain available here.
>
> **Export/import is only needed for customized X-Sense setups.** If you changed X-Sense settings or customized devices, entities, or automation references, export before deleting the old Home Assistant entry. Otherwise, switch the HACS repository source and keep the existing entry; no export/import is needed. See the [transfer guide](https://github.com/Wheemer/ha-xsense/blob/main/UPDATING.md#switching-from-jarnsens-repository) for both paths.

> [!IMPORTANT]
> Entwicklung und Wartung dieser Integration werden unter **[Wheemer/ha-xsense](https://github.com/Wheemer/ha-xsense)** fortgesetzt.
>
> Bitte nutzt dieses Repository für aktuelle Versionen, Dokumentation und neue Fehlermeldungen. Bestehende Diskussionen und Meldungen bleiben hier verfügbar.
>
> **Export/Import ist nur für individuell angepasste X-Sense-Einrichtungen erforderlich.** Wenn ihr X-Sense-Einstellungen geändert oder Geräte, Entitäten oder Automationsverweise angepasst habt, erstellt vor dem Löschen des alten Home-Assistant-Integrationseintrags einen Export. Andernfalls wechselt die HACS-Repository-Quelle und behaltet den bestehenden Integrationseintrag; Export/Import ist dann nicht erforderlich. Beide Wege sind in der [Umstiegsanleitung](https://github.com/Wheemer/ha-xsense/blob/main/UPDATING.md#switching-from-jarnsens-repository) beschrieben.

## Overview (English) / Überblick (Deutsch)

This repository contains the Home Assistant integration for X-Sense devices. It supports X-Sense security, environmental, keypad, and camera devices through Home Assistant and is available in multiple languages for users worldwide.

Dieses Repository enthält die Home Assistant-Integration für X-Sense-Geräte. Es unterstützt X-Sense-Sicherheits-, Umwelt-, Tastenfeld- und Kamerageräte in Home Assistant und ist in mehreren Sprachen verfügbar.

### Documentation / Dokumentation

| Link | Description |
|---|---|
| [English documentation](readme/README_en.md) | Full setup, installation, and usage guide. |
| [Updating and HACS notes](UPDATING.md) | Upgrade notes, HACS update refresh steps, and Home Assistant compatibility notes. |
| [Entity changes](ENTITY_CHANGES.md) | Entity changes that may affect dashboards or automations. |
| [Changelog](CHANGELOG.md) | Release notes for published versions. |

### Recent Improvements / Aktuelle Verbesserungen

- Better X-Sense MQTT shadow handling keeps device state current while reducing unnecessary cloud requests.
- Supported cameras provide Home Assistant live view, motion/AI event entities, private on-demand HLS recording playback, and the X-Sense Recordings sidebar when X-Sense reports the required camera metadata.
- The camera-event blueprint can wait until proxied or retained recording playback is ready before sending mobile notifications, and older imported blueprint copies are refreshed automatically.
- The keypad-code blueprints can run Home Assistant actions when an SKP0A keypad submits a valid X-Sense code, including routing several codes from one automation.
- Home Assistant UI text is localized for the integration setup, options, entities, and X-Sense Recordings panel across the documented language set.
- More reported X-Sense fields are exposed for smoke, CO, water, temperature, humidity, light, keypad, mailbox, motion, door, reminder, warning, and diagnostics.
- Supported device actions and controls include test, mute, fire drill, camera wake, LED light, reminders, alarm/PIR toggles, and volume settings when the X-Sense app reports support.
- SKP0A keypad code submissions are exposed as Home Assistant events for automations.
- X-Sense timestamp fields are shown as readable Home Assistant date/time sensors.

### Available Languages / Verfügbare Sprachen:

| | | |
|---|---|---|
| <img src="https://flagcdn.com/16x12/gb.png" width="16" height="12" alt=""> [English](readme/README_en.md) | <img src="https://flagcdn.com/16x12/de.png" width="16" height="12" alt=""> [Deutsch](readme/README_de.md) | <img src="https://flagcdn.com/16x12/fr.png" width="16" height="12" alt=""> [Français](readme/README_fr.md) |
| <img src="https://flagcdn.com/16x12/es.png" width="16" height="12" alt=""> [Español](readme/README_es.md) | <img src="https://flagcdn.com/16x12/it.png" width="16" height="12" alt=""> [Italiano](readme/README_it.md) | <img src="https://flagcdn.com/16x12/pl.png" width="16" height="12" alt=""> [Polski](readme/README_pl.md) |
| <img src="https://flagcdn.com/16x12/nl.png" width="16" height="12" alt=""> [Nederlands](readme/README_nl.md) | <img src="https://flagcdn.com/16x12/pt.png" width="16" height="12" alt=""> [Português](readme/README_pt.md) | <img src="https://flagcdn.com/16x12/br.png" width="16" height="12" alt=""> [Português (Brasil)](readme/README_pt-BR.md) |
| <img src="https://flagcdn.com/16x12/cz.png" width="16" height="12" alt=""> [Čeština](readme/README_cs.md) | <img src="https://flagcdn.com/16x12/sk.png" width="16" height="12" alt=""> [Slovenčina](readme/README_sk.md) | <img src="https://flagcdn.com/16x12/hu.png" width="16" height="12" alt=""> [Magyar](readme/README_hu.md) |
| <img src="https://flagcdn.com/16x12/ro.png" width="16" height="12" alt=""> [Română](readme/README_ro.md) | <img src="https://flagcdn.com/16x12/si.png" width="16" height="12" alt=""> [Slovenščina](readme/README_sl.md) | <img src="https://flagcdn.com/16x12/hr.png" width="16" height="12" alt=""> [Hrvatski](readme/README_hr.md) |
| <img src="https://flagcdn.com/16x12/dk.png" width="16" height="12" alt=""> [Dansk](readme/README_da.md) | <img src="https://flagcdn.com/16x12/se.png" width="16" height="12" alt=""> [Svenska](readme/README_sv.md) | <img src="https://flagcdn.com/16x12/no.png" width="16" height="12" alt=""> [Norsk](readme/README_no.md) |
| <img src="https://flagcdn.com/16x12/fi.png" width="16" height="12" alt=""> [Suomi](readme/README_fi.md) | <img src="https://flagcdn.com/16x12/ee.png" width="16" height="12" alt=""> [Eesti](readme/README_et.md) | <img src="https://flagcdn.com/16x12/lv.png" width="16" height="12" alt=""> [Latviešu](readme/README_lv.md) |
| <img src="https://flagcdn.com/16x12/lt.png" width="16" height="12" alt=""> [Lietuvių](readme/README_lt.md) | <img src="https://flagcdn.com/16x12/tr.png" width="16" height="12" alt=""> [Türkçe](readme/README_tr.md) | <img src="https://flagcdn.com/16x12/gr.png" width="16" height="12" alt=""> [Ελληνικά](readme/README_el.md) |
| <img src="https://flagcdn.com/16x12/ru.png" width="16" height="12" alt=""> [Русский](readme/README_ru.md) | <img src="https://flagcdn.com/16x12/ua.png" width="16" height="12" alt=""> [Українська](readme/README_uk.md) | <img src="https://flagcdn.com/16x12/il.png" width="16" height="12" alt=""> [עברית](readme/README_he.md) |
| <img src="https://flagcdn.com/16x12/sa.png" width="16" height="12" alt=""> [العربية](readme/README_ar.md) | <img src="https://flagcdn.com/16x12/in.png" width="16" height="12" alt=""> [हिन्दी](readme/README_hi.md) | <img src="https://flagcdn.com/16x12/cn.png" width="16" height="12" alt=""> [简体中文](readme/README_zh-CN.md) |
| <img src="https://flagcdn.com/16x12/tw.png" width="16" height="12" alt=""> [繁體中文](readme/README_zh-TW.md) | <img src="https://flagcdn.com/16x12/jp.png" width="16" height="12" alt=""> [日本語](readme/README_ja.md) | <img src="https://flagcdn.com/16x12/kr.png" width="16" height="12" alt=""> [한국어](readme/README_ko.md) |
| <img src="https://flagcdn.com/16x12/th.png" width="16" height="12" alt=""> [ไทย](readme/README_th.md) | <img src="https://flagcdn.com/16x12/vn.png" width="16" height="12" alt=""> [Tiếng Việt](readme/README_vi.md) | <img src="https://flagcdn.com/16x12/id.png" width="16" height="12" alt=""> [Bahasa Indonesia](readme/README_id.md) |
| <img src="https://flagcdn.com/16x12/ir.png" width="16" height="12" alt=""> [فارسی](readme/README_fa.md) | <img src="https://flagcdn.com/16x12/in.png" width="16" height="12" alt=""> [অসমীয়া](readme/README_as.md) | |

If a language is missing, please let us know, and we will do our best to add it.

Falls eine Sprache fehlt, lassen Sie es uns wissen, und wir bemühen uns, diese hinzuzufügen.
