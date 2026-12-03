# EngNotes Multi-Course Architecture & Workflow

To ensure every course automatically uses your latest updates to `index.html` without duplicating code across repositories, keep a single centralized `EngNotes` repo and store only the course manifest JSON files (plus any external figures/assets) in your course repositories.

---

## 1. Repository Architecture

### A. Central App Repository (e.g., `EngNotes`)
- **Contains:** `index.html` (and any future engine updates) + optional default `course-manifest.json`.
- **Hosted at:** `https://<username>.github.io/EngNotes/`
- **Role:** Acts as the single source of truth for the EngNotes studio application. Whenever you push improvements to `index.html` here, every course immediately benefits.

### B. Main Public Student Course Repository (e.g., `ME377_FA26`)
- **Contains:** Only `course-manifest.json` (and optional `figures/` folder if you choose not to inline images). **Do not copy `index.html` into course repos.**
- **Hosted at:** `https://<username>.github.io/ME377_FA26/`
- **Student Manifest URL:** `https://<username>.github.io/ME377_FA26/course-manifest.json`
- **Role:** Publicly accessible manifest containing only pages marked **🌐 Public**.

### C. Private Instructor Course Repository (e.g., `ME377_FA26_Instructor`)
- **Contains:** `instructor-manifest.json` (stored in a private GitHub repository).
- **Instructor Manifest URL:** `https://<username>.github.io/ME377_FA26_Instructor/instructor-manifest.json` (or loaded via **☁ Sync → ↑ Merge Manifest File**).
- **Role:** Stores your complete course notebook—including **🌐 Public** pages, **🔒 Private** instructor-only pages, worked assignment solution keys, and all stylus annotations—for multi-device cloud backup and teaching across computers.

---

## 2. How Students & You Open a Course

Because `index.html` includes built-in `?manifest=` URL discovery (`autoDiscoverManifestIfFresh`), you launch any course by passing its manifest URL to your central EngNotes deployment:

```text
[https://kirknguyenle.github.io/SmartSession/?manifest=https://kirknguyenle.github.io/GF_Pilots_1/course-manifest.json](https://kirknguyenle.github.io/SmartSession/?manifest=https://kirknguyenle.github.io/GF_Pilots_1/course-manifest.json)
