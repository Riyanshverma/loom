-- The content directory under the Postgres authority (docs/architecture/content-directory.md):
-- each content namespace's numeric id and the content shards that hold its documents, each
-- org's numeric id, and the shard registry: the shards, the warehouses that hold them and
-- their members. Only server/core/content_directory.py writes these tables. No memory or
-- document content.

-- The low 48 bits of the org and namespace ids this cell issues; the cell's number
-- (LOOM_CELL_NUMBER) fills the high bits. A sequence never goes back, so no id is issued twice.
CREATE SEQUENCE IF NOT EXISTS loom.content_org_ids AS bigint
    MINVALUE 1 MAXVALUE 281474976710655 NO CYCLE;
CREATE SEQUENCE IF NOT EXISTS loom.content_ns_ids AS bigint
    MINVALUE 1 MAXVALUE 281474976710655 NO CYCLE;
CREATE SEQUENCE IF NOT EXISTS loom.content_shard_ids AS bigint MINVALUE 1 NO CYCLE;

-- One row per org with a content namespace: the numeric id every shard key leads with.
CREATE TABLE IF NOT EXISTS loom.content_orgs (
    org text COLLATE "C" PRIMARY KEY,
    org_id bigint NOT NULL CHECK (org_id > 0)
);

-- One row per warehouse: its members, each {"name": endpoint, "inserts": bool, "spare": bool,
-- "started_at": the start time it was last found warm, or null}.
CREATE TABLE IF NOT EXISTS loom.content_warehouses (
    warehouse text COLLATE "C" PRIMARY KEY,
    services jsonb NOT NULL CHECK (jsonb_typeof(services) = 'array')
);

-- One row per content shard: a database in a warehouse. A pooled shard's org is ''; a
-- dedicated shard's is the one org it holds. `closed` takes no new namespace.
CREATE TABLE IF NOT EXISTS loom.content_shards (
    org text COLLATE "C" NOT NULL,
    shard bigint NOT NULL CHECK (shard > 0),
    kind text NOT NULL CHECK (kind IN ('pooled', 'dedicated')),
    warehouse text COLLATE "C" NOT NULL REFERENCES loom.content_warehouses (warehouse),
    database text COLLATE "C" NOT NULL CHECK (database ~ '^[a-z][a-z0-9_]{0,62}$'),
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'closed')),
    target_bytes bigint NOT NULL CHECK (target_bytes > 0),
    PRIMARY KEY (org, shard),
    CHECK ((kind = 'pooled') = (org = ''))
);
CREATE INDEX IF NOT EXISTS content_shards_by_shard ON loom.content_shards (shard);
CREATE INDEX IF NOT EXISTS content_shards_by_warehouse ON loom.content_shards (warehouse);

-- One row per content namespace, mirrors included, made in the transaction that creates the
-- namespace. `shard` lists [{"first": bucket, "last": bucket, "shard": id}], one entry
-- covering every writer bucket unless the namespace spreads over shards; `target` holds a
-- move's target entries in the same form while the row is `moving`, and is empty otherwise.
-- Written only when the placement changes, never by a write batch.
CREATE TABLE IF NOT EXISTS loom.content_namespaces (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    ns_id bigint NOT NULL CHECK (ns_id > 0),
    shard jsonb NOT NULL CHECK (jsonb_typeof(shard) = 'array' AND jsonb_array_length(shard) > 0),
    target jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(target) = 'array'),
    state text NOT NULL DEFAULT 'active'
        CHECK (state IN ('active', 'moving', 'restoring', 'dropping')),
    generation bigint NOT NULL DEFAULT 1 CHECK (generation >= 1),
    writer_buckets integer NOT NULL DEFAULT 1 CHECK (writer_buckets BETWEEN 1 AND 64),
    version bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (org, namespace),
    UNIQUE (org, ns_id),
    CHECK ((state = 'moving') = (target <> '[]'::jsonb))
);
