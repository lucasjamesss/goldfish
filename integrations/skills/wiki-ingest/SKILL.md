---
name: wiki-ingest
description: Compile what goldfish has not yet folded into its wiki, then health-check it.
disable-model-invocation: true
---

Bring the goldfish wiki up to date. Work through these steps; each ends on its check.

1. Call `goldfish_wiki(page="schema")` and `goldfish_wiki()`. Done when you know the conventions and have the index.
2. Call `goldfish_wiki_lint()`. It returns findings, the ingest queue (notes and recent sessions no page cites) and
   `next_steps` in order.
3. **This session first.** If this session decided, built, learnt or changed something that outlives it, update
   every page it touches: read the page with `goldfish_wiki(page=...)`, revise the whole body (keep what is still
   true, move superseded facts to "Decisions" or "Contradictions"), write it with `goldfish_wiki_write`, citing
   `session:<id>` or the files involved. Create a page for any new project, person, tool or decision.
4. **Notes queue.** For each note in the queue, newest first: `goldfish_recall(name=...)`, decide which pages it
   belongs to (often more than one), fold it in, and add `note:<name>` to their sources. Done when
   `ingest_queue.notes_total` is 0, or the user tells you to stop.
5. **Sessions queue.** For each recent session in the queue that did real work: read it with `goldfish_search`
   (query by its opening ask), then update the pages for its projects, citing `session:<id>`. Skip sessions that
   were only questions or small edits.
6. **Findings.** Fix broken links, link orphans from a related page, add sources to unsourced pages, refresh pages
   older than a note they cite. Leave real contradictions in place with both sides cited.
7. Call `goldfish_wiki_lint()` again. Report to the user: pages created, pages updated, what is left in the queue,
   and any contradiction that needs their decision.

Never write a secret into a page. Never invent a fact to fill a section: leave the section out.
