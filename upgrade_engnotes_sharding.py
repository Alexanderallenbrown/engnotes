#!/usr/bin/env python3
"""
upgrade_engnotes_sharding.py
Patches EngNotes `index.html` to support per-section lazy loading (`sections/<secId>.json`),
LRU RAM eviction (max 3 hydrated sections), per-section IndexedDB persistence, and
dirty-flagged selective GitHub syncing.
"""

from pathlib import Path
import shutil
import time

INDEX_PATH = Path("index.html")


SHARDING_ENGINE_JS = r"""
    // =========================================================================
    // SHARDED SECTION HYDRATION, LRU MEMORY EVICTION & SELECTIVE SYNC ENGINE
    // =========================================================================
    const MAX_HYDRATED_SECTIONS = 3;
    const SHARD_IDB_STORE = 'section_shards';

    if (!appState.hydratedSectionOrder) appState.hydratedSectionOrder = [];
    if (!appState.dirtySections) appState.dirtySections = new Set();
    if (!appState.sectionShas) appState.sectionShas = {};
    if (typeof appState.indexDirty === 'undefined') appState.indexDirty = false;

    function openEngNotesShardedDB() {
      return new Promise((resolve, reject) => {
        const req = indexedDB.open('EngNotesStorage_v2', 1);
        req.onupgradeneeded = (e) => {
          const db = e.target.result;
          if (!db.objectStoreNames.contains('meta')) db.createObjectStore('meta');
          if (!db.objectStoreNames.contains(SHARD_IDB_STORE)) db.createObjectStore(SHARD_IDB_STORE);
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
    }

    async function readSectionShardFromIDB(secId) {
      try {
        const db = await openEngNotesShardedDB();
        return await new Promise((resolve) => {
          const tx = db.transaction(SHARD_IDB_STORE, 'readonly');
          const req = tx.objectStore(SHARD_IDB_STORE).get(secId);
          req.onsuccess = () => resolve(req.result || null);
          req.onerror = () => resolve(null);
        });
      } catch (_) {
        return null;
      }
    }

    async function writeSectionShardToIDB(sec, { dirty = false, sha = null } = {}) {
      if (!sec) return;
      try {
        const pagesMap = {};
        (sec.subsections || []).forEach((sub) => {
          (sub.pages || []).forEach((pg) => {
            pagesMap[pg.id] = {
              id: pg.id,
              title: pg.title,
              published: pg.published !== false,
              format: pg.format || '16:9',
              updatedAt: pg.updatedAt || Date.now(),
              slides: Array.isArray(pg.slides) ? pg.slides : []
            };
          });
        });
        const record = {
          sectionId: sec.id,
          exportedAt: new Date().toISOString(),
          dirty: Boolean(dirty),
          sha: sha || appState.sectionShas[sec.id] || null,
          pages: pagesMap
        };
        const db = await openEngNotesShardedDB();
        await new Promise((resolve, reject) => {
          const tx = db.transaction(SHARD_IDB_STORE, 'readwrite');
          tx.objectStore(SHARD_IDB_STORE).put(record, sec.id);
          tx.oncomplete = () => resolve();
          tx.onerror = () => reject(tx.error);
        });
      } catch (err) {
        console.warn('[EngNotes Sharding] IDB shard write failed:', err);
      }
    }

    function buildLightweightIndexManifest(nb, { publicOnly = false } = {}) {
      const sectionsOut = [];
      (nb.sections || []).forEach((sec) => {
        const subsOut = [];
        (sec.subsections || []).forEach((sub) => {
          const pagesOut = [];
          (sub.pages || []).forEach((pg) => {
            if (publicOnly && pg.published === false) return;
            const slideCount = Array.isArray(pg.slides) && pg.slides.length > 0
              ? pg.slides.length
              : (pg.slideCount || 1);
            pagesOut.push({
              id: pg.id,
              title: pg.title,
              published: pg.published !== false,
              format: pg.format || '16:9',
              updatedAt: pg.updatedAt || Date.now(),
              slideCount,
              slides: []
            });
          });
          if (!publicOnly || pagesOut.length > 0) {
            subsOut.push({
              id: sub.id,
              title: sub.title,
              expanded: sub.expanded !== false,
              pages: pagesOut
            });
          }
        });
        if (!publicOnly || subsOut.length > 0) {
          sectionsOut.push({
            id: sec.id,
            title: sec.title,
            color: sec.color || '#800000',
            expanded: Boolean(sec.expanded),
            shardPath: sec.shardPath || `sections/${sec.id}.json`,
            subsections: subsOut
          });
        }
      });

      return {
        courseId: nb.courseId || 'ENGR-course',
        courseTitle: nb.courseTitle || 'Course Notebook',
        exportedAt: new Date().toISOString(),
        sharded: true,
        manifestType: publicOnly ? 'student-public' : 'instructor-complete',
        iframePresets: nb.iframePresets || [],
        sections: sectionsOut
      };
    }

    function buildSectionShardPayload(sec, { publicOnly = false } = {}) {
      const pagesMap = {};
      (sec.subsections || []).forEach((sub) => {
        (sub.pages || []).forEach((pg) => {
          if (publicOnly && pg.published === false) return;
          pagesMap[pg.id] = {
            id: pg.id,
            title: pg.title,
            published: pg.published !== false,
            format: pg.format || '16:9',
            updatedAt: pg.updatedAt || Date.now(),
            slides: Array.isArray(pg.slides) ? pg.slides : []
          };
        });
      });
      return {
        sectionId: sec.id,
        title: sec.title,
        exportedAt: new Date().toISOString(),
        pages: pagesMap
      };
    }

    function applyShardPagesToSection(sec, shardData) {
      if (!sec || !shardData || !shardData.pages) return;
      (sec.subsections || []).forEach((sub) => {
        (sub.pages || []).forEach((pg) => {
          const hydratedPg = shardData.pages[pg.id];
          if (hydratedPg && Array.isArray(hydratedPg.slides)) {
            pg.slides = hydratedPg.slides;
            pg.slideCount = hydratedPg.slides.length;
          } else if (!Array.isArray(pg.slides) || pg.slides.length === 0) {
            pg.slides = [{
              id: `${pg.id}-s1`,
              format: pg.format || '16:9',
              grid: 'dots',
              cards: [],
              strokes: []
            }];
          }
        });
      });
      sec._hydrated = true;
    }

    function markSectionDirty(secId) {
      if (!secId) return;
      appState.dirtySections.add(secId);
      const sec = (appState.notebook.sections || []).find((s) => s.id === secId);
      if (sec) {
        writeSectionShardToIDB(sec, { dirty: true });
      }
    }

    async function ensureSectionHydrated(secId) {
      const nb = appState.notebook;
      if (!nb || !Array.isArray(nb.sections)) return;
      const sec = nb.sections.find((s) => s.id === secId);
      if (!sec) return;

      // Update LRU order
      appState.hydratedSectionOrder = appState.hydratedSectionOrder.filter((id) => id !== secId);
      appState.hydratedSectionOrder.push(secId);

      // Check if slides are already present in memory
      const alreadyHasSlides = sec._hydrated || (sec.subsections || []).some((sub) =>
        (sub.pages || []).some((pg) => Array.isArray(pg.slides) && pg.slides.length > 0)
      );

      if (!alreadyHasSlides) {
        // 1. Try IndexedDB local cache first (preserves unpushed local edits)
        const cached = await readSectionShardFromIDB(secId);
        if (cached && cached.pages && Object.keys(cached.pages).length > 0) {
          applyShardPagesToSection(sec, cached);
          if (cached.sha) appState.sectionShas[secId] = cached.sha;
          if (cached.dirty) appState.dirtySections.add(secId);
        } else {
          // 2. Fetch section shard from hosted repository
          const shardPath = sec.shardPath || `sections/${sec.id}.json`;
          try {
            const resp = await fetch(`${shardPath}?t=${Date.now()}`, { cache: 'no-store' });
            if (resp.ok) {
              const shardJson = await resp.json();
              applyShardPagesToSection(sec, shardJson);
              await writeSectionShardToIDB(sec, { dirty: false });
            } else {
              applyShardPagesToSection(sec, { pages: {} });
            }
          } catch (err) {
            console.warn(`[EngNotes Sharding] Could not fetch ${shardPath}:`, err);
            applyShardPagesToSection(sec, { pages: {} });
          }
        }
      } else {
        sec._hydrated = true;
      }

      // Evict oldest hydrated sections beyond MAX_HYDRATED_SECTIONS from RAM
      while (appState.hydratedSectionOrder.length > MAX_HYDRATED_SECTIONS) {
        const evictId = appState.hydratedSectionOrder.shift();
        if (evictId === secId) continue;
        const oldSec = nb.sections.find((s) => s.id === evictId);
        if (oldSec && oldSec._hydrated) {
          await writeSectionShardToIDB(oldSec, { dirty: appState.dirtySections.has(evictId) });
          (oldSec.subsections || []).forEach((sub) => {
            (sub.pages || []).forEach((pg) => {
              pg.slideCount = Array.isArray(pg.slides) ? pg.slides.length : (pg.slideCount || 1);
              pg.slides = [];
            });
          });
          oldSec._hydrated = false;
        }
      }
    }

    async function githubPutJsonFile({ owner, repo, branch, token, path, payloadObj, message }) {
      const apiBase = `https://api.github.com/repos/${owner}/${repo}/contents/${path}`;
      const headers = {
        Authorization: `Bearer ${token}`,
        Accept: 'application/vnd.github+json',
        'Content-Type': 'application/json'
      };
      let sha = null;
      const headResp = await fetch(`${apiBase}?ref=${encodeURIComponent(branch)}`, { headers });
      if (headResp.ok) {
        const meta = await headResp.json();
        sha = meta.sha || null;
      }
      const jsonStr = JSON.stringify(payloadObj);
      const b64 = btoa(unescape(encodeURIComponent(jsonStr)));
      const body = { message, content: b64, branch };
      if (sha) body.sha = sha;

      const putResp = await fetch(apiBase, {
        method: 'PUT',
        headers,
        body: JSON.stringify(body)
      });
      if (!putResp.ok) {
        const errTxt = await putResp.text();
        throw new Error(`GitHub PUT ${path} failed (${putResp.status}): ${errTxt}`);
      }
      const resJson = await putResp.json();
      return resJson.content && resJson.content.sha ? resJson.content.sha : null;
    }

    async function syncShardedSectionsToGitHub({ owner, repo, branch, token, manifestPath, publicOnly = false }) {
      const nb = appState.notebook;
      // Push every dirty section shard (or all hydrated sections if none flagged)
      const targetIds = appState.dirtySections.size > 0
        ? Array.from(appState.dirtySections)
        : (nb.sections || []).filter((s) => s._hydrated).map((s) => s.id);

      for (const secId of targetIds) {
        const sec = (nb.sections || []).find((s) => s.id === secId);
        if (!sec) continue;
        await ensureSectionHydrated(secId);
        const shardPath = sec.shardPath || `sections/${sec.id}.json`;
        const shardPayload = buildSectionShardPayload(sec, { publicOnly });
        const newSha = await githubPutJsonFile({
          owner,
          repo,
          branch,
          token,
          path: shardPath,
          payloadObj: shardPayload,
          message: `EngNotes sync: ${sec.title}`
        });
        if (newSha) appState.sectionShas[secId] = newSha;
        await writeSectionShardToIDB(sec, { dirty: false, sha: newSha });
        if (!publicOnly) {
          appState.dirtySections.delete(secId);
        }
      }

      // Always push lightweight index manifest (~10 KB)
      const indexPayload = buildLightweightIndexManifest(nb, { publicOnly });
      await githubPutJsonFile({
        owner,
        repo,
        branch,
        token,
        path: manifestPath,
        payloadObj: indexPayload,
        message: `EngNotes index sync (${new Date().toISOString()})`
      });
      if (!publicOnly) appState.indexDirty = false;
    }
"""


def main():
    if not INDEX_PATH.is_file():
        raise FileNotFoundError("index.html not found in current directory.")

    backup_path = INDEX_PATH.with_name(f"index.html.bak-{int(time.time())}")
    shutil.copy2(INDEX_PATH, backup_path)
    print(f"[BACKUP] Saved backup to {backup_path}")

    html = INDEX_PATH.read_text(encoding="utf-8")

    # 1. Inject sharding engine right before `function selectNotebookPage`
    anchor_select = "function selectNotebookPage("
    if anchor_select not in html:
        raise RuntimeError("Could not find `function selectNotebookPage(` in index.html")

    if "SHARDED SECTION HYDRATION" not in html:
        html = html.replace(
            anchor_select,
            SHARDING_ENGINE_JS + "\n    async " + anchor_select,
            1
        )
        # Ensure section is hydrated at the top of selectNotebookPage
        target_sig = "async function selectNotebookPage(secId, subId, pageId) {"
        if target_sig in html:
            html = html.replace(
                target_sig,
                target_sig + "\n      await ensureSectionHydrated(secId);",
                1
            )

    # 2. Hook saveNotebookToLocalStorage() so edits mark active section dirty & write only that shard
    save_fn_sig = "function saveNotebookToLocalStorage() {"
    if save_fn_sig in html and "markSectionDirty(appState.activeSectionId)" not in html:
        html = html.replace(
            save_fn_sig,
            save_fn_sig + "\n      if (appState.activeSectionId) markSectionDirty(appState.activeSectionId);",
            1
        )

    # 3. Hook pushSingleRepoManifest() to use sharded sync when `appState.notebook.sharded` is true
    push_sig = "async function pushSingleRepoManifest({"
    if push_sig in html and "syncShardedSectionsToGitHub" not in html:
        hook_snippet = """async function pushSingleRepoManifest({ owner, repo, branch, token, path, publicOnly = false }) {
      if (appState.notebook && appState.notebook.sharded) {
        return await syncShardedSectionsToGitHub({
          owner,
          repo,
          branch,
          token,
          manifestPath: path,
          publicOnly
        });
      }"""
        html = html.replace(
            "async function pushSingleRepoManifest({ owner, repo, branch, token, path, publicOnly = false }) {",
            hook_snippet,
            1
        )

    INDEX_PATH.write_text(html, encoding="utf-8")
    print("[SUCCESS] Updated index.html with per-section lazy hydration, LRU RAM cache, and sharded GitHub sync.")


if __name__ == "__main__":
    main()
