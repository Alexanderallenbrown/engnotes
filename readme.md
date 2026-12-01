# EngNotes Multi-Course Architecture & Workflow

To ensure every course automatically uses your latest updates to `index.html` without duplicating code across repositories, **keep a single centralized EngNotes repo** and store **only the `course-manifest.json` (plus any external figures/assets)** in each individual course repository.

---

## 1. Repository Architecture

### A. Central App Repository (e.g., `EngNotes`)
* **Contains:** `index.html` (and any future engine updates) + optional default `course-manifest.json`.
* **Hosted at:** `https://<username>.github.io/EngNotes/`
* **Role:** Acts as the single source of truth for the EngNotes studio application. Whenever you push improvements to `index.html` here, every course immediately benefits.

### B. Individual Course Repositories (e.g., `ME377_FA26`, `ME477_SP27`)
* **Contains:** **Only** `course-manifest.json` (and optional `figures/` folder if you choose not to inline images). **Do not copy `index.html` into course repos.**
* **Hosted at:** `https://<username>.github.io/ME377_FA26/`
* **Manifest URL:** `https://<username>.github.io/ME377_FA26/course-manifest.json`

---

## 2. How Students & You Open a Course

Because `index.html` already includes built-in `?manifest=` URL discovery (`autoDiscoverManifestIfFresh`), you launch any course by passing its manifest URL to your central EngNotes deployment:

```text
https://<username>.github.io/EngNotes/?manifest=https://<username>.github.io/ME377_FA26/course-manifest.json
```

* **For Students (LMS / Canvas Link):** Post that exact link on Canvas/Moodle. When students click it, EngNotes fetches that course's `course-manifest.json` and loads it into their browser's IndexedDB.
* **For You (Live Lecture & Editing):** Bookmark that link for each course you teach.
  * When you edit slides or write live ink during lecture, changes save immediately to your local **IndexedDB**.
  * When you want to publish updates back to the course repo, click **`☁ Sync` → `↑ Publish to GitHub`**, entering that course's repository name (`ME377_FA26`) and `course-manifest.json`.

*(Optional Quality-of-Life Tip: If you want a short, clean URL like `https://<username>.github.io/ME377_FA26/` to redirect automatically, you can put a tiny 5-line `<meta http-equiv="refresh" ...>` redirect `index.html` in the course repo pointing to the central `?manifest=` URL—that way you still never maintain app code in the course repo.)*

---

## 3. Step-by-Step Workflow for Setting Up a New Course

1. **Create the Course Repository:**
   * Create a new GitHub repo (e.g., `ME477_Motorsport`) and enable **GitHub Pages** (Deploy from branch `main` / root).
2. **Generate the Initial `course-manifest.json`:**
   * **Option A (Fresh 15-Week Course):** Open `https://<username>.github.io/EngNotes/`, click **`Reset Template`** in the bottom-left of the Notebook drawer, edit the course title, and click **`☁ Sync` → `↓ Download Manifest`**.
   * **Option B (Migrating Existing Material):** Run one of the migrator scripts locally:
     * Jupyter RISE slides: `python3 migrate_ipynb_to_engnotes.py --slides-dir ./slides --out course-manifest.json`
     * Jupyter Book / HTML site: `python3 migrate_jupyter_html_to_engnotes.py --url "..." --out course-manifest.json`
     * PDF decks: `python3 migrate_pdfs_to_engnotes.py --pdf-dir ./pdfs --out course-manifest.json`
     * OneNote export: `python3 migrate_onenote_to_engnotes.py --input ./notes.mht --out course-manifest.json`
3. **Commit `course-manifest.json` to the Course Repo:**
   * Push `course-manifest.json` to the root of `ME477_Motorsport`.
4. **Launch & Publish Updates Anytime:**
   * Open `https://<username>.github.io/EngNotes/?manifest=https://<username>.github.io/ME477_Motorsport/course-manifest.json`.
   * Use **`☁ Sync`** inside EngNotes to push live lecture annotations or new slides directly to `ME477_Motorsport/course-manifest.json`.
