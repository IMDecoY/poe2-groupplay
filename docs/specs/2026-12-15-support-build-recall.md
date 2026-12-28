# Support-build recall (cursebots, aurabots, cullers)

**Status:** done (R1 8b43c5fa, R1b cap fix) · **Base:** 15646ad · lite spec

## Goal
The site's main purpose is to find group/support builds early. The user's reference finds are two 1.0 cursebots on poe.ninja (filters: spiritgems=Blasphemy, spiritlinkedgems-Blasphemy=Temporal Chains,Elemental Weakness, keypassives=Whispers of Doom, one character from a Traditional-Chinese account). Research found none of this.
- Root cause 1: query vocabulary has no curse-bot terms at all (only aurabot/culler).
- Root cause 2: Traditional-Chinese community (Taiwan, Bahamut forum.gamer.com.tw) is not searched.
- Root cause 3, out of scope: player data lives on poe.ninja, whose builds API (/api/protected/...) is internal → not used. It needs poe.ninja's permission (user decision).

## Tasks
- R1 (plan.py):
  - add archetype vocabulary to TEMPLATES, VIDEO_TOPICS, PATCH_TOPICS, REDDIT_TERMS, FORUM_TARGETS:
    - curse bot: "curse bot", "cursebot", "curse support Blasphemy", "Whispers of Doom curse";
    - aura stacker: "aura stacker";
    - banner support: "banner support";
  - Simplified CN topics: "诅咒辅助 亵渎 组队", "光环辅助 光环堆叠";
  - Traditional CN topics, new constant CN_TW_TOPICS: "詛咒輔助 褻瀆 組隊", "光環輔助 組隊", "流亡黯道2 輔助 組隊"; Taiwan uses 流亡黯道 for PoE;
  - add "forum.gamer.com.tw" to the CN site list, used with Traditional topics.
  - Keep the per-family caps as they are.
- R2 (gear.py): ROLE_KEYWORDS curse → "curse bot". `_search` for skill-less curse builds also tries "Blasphemy Whispers of Doom".
- R3 (extract.py): the archetype hint in the prompt names curse bots, stays ≤ 70 lines.
- Criteria:
  - WHEN a run is planned THE SYSTEM SHALL include ≥1 curse-bot query in general, video, reddit and chinese families (test_plan).
  - WHEN a curse build has no usable skill THE SYSTEM SHALL search pobb.in for "<asc> curse bot" and "<asc> Blasphemy Whispers of Doom" (test_gear).

## Round 2 (2026-12-15), after run #30
Run #30 findings:
- The new curse queries do return good hits: pobb.in "Hybrid Blasphemy" PoBs; DevilCat "組隊詛咒師" (party curse support); Bahamut threads.
- But no Taiwanese page was fetched. rank.py's keyword regex has no curse terms and no Traditional Chinese terms, and _POE2 has no 流亡黯道, so those results score ~0 and fall behind the fetch budget (120).

Tasks:
- S1 (rank.py): keywords add curse|cursebot|blasphemy|whispers of doom|banner, Simplified 诅咒|亵渎, and Traditional 組隊|多人|輔助|光環|詛咒|褻瀆|瀆神|稀有度|收益|刷圖|帶刷|掉落. _POE2 adds 流亡黯道\s*2|流亡2.
- S2 (site watch): a sitemap-driven source for build sites that allow crawling. First entry: DevilCat (devilcatpoe.com, Taiwanese PoE2 build site; robots "Allow: /").
  - Each run reads the sitemap and queues /builds/<slug> pages: zh-TW originals; skip /en/ duplicates, class-* index pages and *-leveling guides.
  - Up to 15 per run, fetched before the ranked list. Pages unchanged since their last fetch are skipped by the existing content-hash logic.
  - urls.py classifies devilcatpoe.com/builds/ pages as kind "guide".

Round 2 outcome (2026-12-15): S1 done (Qwen). S2: Qwen wrote sitewatch.py and ran out of context (compaction failed). The orchestrator wired it into `_run_local` (`_with_site_watch`; `Deps.site_watch`, tests default to off) and added unknown-pages-first ordering plus the /builds/ index exclude. Live check found that the fetcher sent the XML sitemap through Firecrawl (Markdown), so `.xml` now bypasses Firecrawl. Tests by Qwen (S3) plus a fetch test. Gates green.

## Round 3 (2026-12-15), after runs #32/#34
Findings: the DevilCat party curse guide was read (13 verified items), but:
(a) every claim got stance "outdated" because the guide says "0.5". Under D6 that gives confidence 0 (Mercenary Curse support 0.0, Slow Chronomancer 0.125). Early in a league almost every guide is from the previous patch, so zeroing them defeats early detection;
(b) 智勇軍師 became "Strategist" (the TW name for Tactician). The glossary is Simplified-only: its link regex accepts only /cn/ hrefs, so poe2db.tw/tw/ yields only 339 junk pairs.

Tasks:
- T1 (glossary): `_LINK_RE`/`_SLUG_RE` accept `/cn/` or `/tw/` prefixes. `poe2gp glossary refresh` fetches both https://poe2db.tw/cn/ and https://poe2db.tw/tw/ and merges them (cn first, first wins). The bundled seed/cn_glossary.json is regenerated with both scripts (the orchestrator runs the refresh). Tests: a /tw/ link parses; refresh merges both bases.
- T2 (stance + scoring):
  - Prompt (extract.py rule 11 and both agent prompts in pipeline.py): "outdated" only when the text itself says the build/method is outdated, replaced or no longer applies. A guide written for an earlier patch without such a statement is judged by what it says (usually "recommends").
  - score.py: a claim whose data `league_or_patch` names an earlier major.minor patch than the league's patch is "older_patch". It counts with PREVIOUS_PATCH_FACTOR = 0.5 and is never "fresh evidence". No patch number, or the same/newer one → unchanged. Stance nerfed/outdated still counts 0.
  - Tests: a 0.5 claim in a 1.0.0 league weighs half; "1.0" and None weigh fully; nerfed is still 0.
- Data: after T1/T2, re-extract the DevilCat curse guide (`research --reprocess`) and rescore.
