# Blackboard Archive

The bounded context for archiving a Blackboard Learn course: turning live course pages and linked materials into a verified, auditable local archive.

## Language

### Archive structure

**Course Archive**:
A local directory holding one Blackboard course's published **Snapshot**, acquired **Files**, and **Resource** records.
_Avoid_: Course folder, backup, mirror

**Snapshot**:
A published, verified record of a course's pages, hierarchy, and discovered links at a point in time.
_Avoid_: Course tree, generation, crawl

**Resource**:
An acquirable item linked from a **Snapshot**—such as an attachment, external document, reading list, YouTube caption set, Panopto recording, or opt-in course gradebook export—tracked under one stable identity across **Snapshots**.
_Avoid_: Asset, item, artifact

**File**:
A concrete local file stored in a **Course Archive** and registered under one or more **Resources** with its content digest and size.
_Avoid_: Copy, artifact, download

### Acquisition phases

**Capture**:
The phase that reads course pages and hierarchy from Blackboard and publishes a verified **Snapshot** without downloading linked **Resources**.
_Avoid_: Crawl, page sync

**Fetch**:
The phase that acquires and verifies **Files** for required **Resources** against the published **Snapshot**.
_Avoid_: Sync, download, materialization

### Completeness and review

**Coverage**:
The archive-wide accounting of every expected **Resource** in the **Snapshot**: locally available, **Gap**, or **Exclusion**.
_Avoid_: Run outcome, sync status

**Run Outcome**:
The completion state of one command invocation; a complete **Run Outcome** does not imply complete **Coverage**.
_Avoid_: Readiness, coverage

**Decision**:
A reviewed instruction (`fetch`, `unavailable`, or `exclude`) recorded against one **Resource** with a written reason.
_Avoid_: Override, ignore, defer

**Gap**:
An expected **Resource** that is not locally available and not excluded; a **Resource** with an `unavailable` **Decision** remains a **Gap**.
_Avoid_: Missing file, error

**Exclusion**:
A **Resource** removed from **Coverage** scope by an `exclude` **Decision**; reported separately and never counted as acquired.
_Avoid_: Ignore, skip
