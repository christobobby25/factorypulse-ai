"""Operations domains (M5): production, quality, supply chain and inventory; business incidents; approval targets.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10

Every table follows the tenant conventions of 0001: ``organization_id`` on every row, composite foreign keys to the
parent's ``(organization_id, id)`` so a row can never reference another tenant's parent, ``scope_path`` for scope
checks, forced row-level security. Deviation from doc 02 §2.5: lots are their own table (``material_lots``) instead
of a ``lot_number`` column on ``inventory_items``, because one stocked item receives many lots over time and quality
correlation needs the lot and its supplier per batch.
"""

from alembic import op

from factorypulse.authz.sync import sync_catalog

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TENANT_TABLES = [
    "suppliers",
    "inventory_items",
    "material_lots",
    "purchase_orders",
    "purchase_order_lines",
    "inventory_movements",
    "production_orders",
    "production_batches",
    "batch_material_lots",
    "production_metrics",
    "quality_inspections",
    "defects",
    "integration_events",
]
ORG_PATH_CHECK = "CHECK (subpath(scope_path, 0, 1) = text2ltree('o_' || replace(organization_id::text, '-', '')))"
AUDIT_COLS = """
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    created_by  uuid,
    updated_by  uuid,
    version     integer NOT NULL DEFAULT 1
"""


def upgrade() -> None:
    # ------------------------------------------------------------------ supply chain and inventory
    op.execute(f"""
        CREATE TABLE suppliers (
            id                    uuid PRIMARY KEY,
            organization_id       uuid NOT NULL REFERENCES organizations(id),
            code                  varchar(20) NOT NULL,
            name                  varchar(200) NOT NULL,
            country               char(2) NOT NULL,
            status                varchar(10) NOT NULL DEFAULT 'ACTIVE'
                                    CHECK (status IN ('ACTIVE','AT_RISK','DISRUPTED','INACTIVE')),
            on_time_delivery_rate numeric(5,4) NOT NULL DEFAULT 0.95 CHECK (on_time_delivery_rate BETWEEN 0 AND 1),
            quality_rating        numeric(3,2) NOT NULL DEFAULT 4.00 CHECK (quality_rating BETWEEN 0 AND 5),
            lead_time_days        integer NOT NULL CHECK (lead_time_days BETWEEN 0 AND 365),
            status_note           text,                    -- UNTRUSTED: supplier messages arrive here via ERP
            scope_path            ltree NOT NULL,          -- organization level: suppliers serve every plant
            {AUDIT_COLS},
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, code),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE inventory_items (
            id                    uuid PRIMARY KEY,
            organization_id       uuid NOT NULL,
            factory_id            uuid NOT NULL,
            sku                   varchar(40) NOT NULL,
            description           varchar(300) NOT NULL,
            item_type             varchar(14) NOT NULL
                                    CHECK (item_type IN ('RAW_MATERIAL','COMPONENT','SPARE_PART','FINISHED_GOOD')),
            unit                  varchar(10) NOT NULL,
            unit_cost             numeric(12,2) NOT NULL CHECK (unit_cost >= 0),
            quantity_on_hand      numeric(14,3) NOT NULL CHECK (quantity_on_hand >= 0),
            quantity_reserved     numeric(14,3) NOT NULL DEFAULT 0 CHECK (quantity_reserved >= 0),
            reorder_point         numeric(14,3) NOT NULL CHECK (reorder_point >= 0),
            safety_stock          numeric(14,3) NOT NULL CHECK (safety_stock >= 0),
            daily_usage           numeric(14,3) NOT NULL DEFAULT 0 CHECK (daily_usage >= 0),
            preferred_supplier_id uuid,
            scope_path            ltree NOT NULL,          -- the factory
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            FOREIGN KEY (organization_id, preferred_supplier_id) REFERENCES suppliers (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, factory_id, sku),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON inventory_items (organization_id, factory_id) WHERE quantity_on_hand <= reorder_point;
        CREATE INDEX ON inventory_items USING gist (scope_path);

        CREATE TABLE material_lots (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL,
            inventory_item_id uuid NOT NULL,
            supplier_id       uuid,
            lot_number        varchar(40) NOT NULL,
            received_at       timestamptz NOT NULL,
            quantity_received numeric(14,3) NOT NULL CHECK (quantity_received > 0),
            scope_path        ltree NOT NULL,
            FOREIGN KEY (organization_id, inventory_item_id) REFERENCES inventory_items (organization_id, id),
            FOREIGN KEY (organization_id, supplier_id) REFERENCES suppliers (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, inventory_item_id, lot_number),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE purchase_orders (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL,
            po_number           varchar(20) NOT NULL,
            supplier_id         uuid NOT NULL,
            factory_id          uuid NOT NULL,
            approval_request_id uuid UNIQUE,              -- executed exactly once per approval
            status              varchar(20) NOT NULL CHECK (status IN ('DRAFT','PENDING_APPROVAL','APPROVED','SENT',
                                  'PARTIALLY_RECEIVED','RECEIVED','CANCELLED','DELAYED')),
            total_amount        numeric(14,2) NOT NULL CHECK (total_amount >= 0),
            currency            char(3) NOT NULL DEFAULT 'USD',
            expected_delivery   date,
            promised_delivery   date,
            scope_path          ltree NOT NULL,          -- the factory
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, supplier_id) REFERENCES suppliers (organization_id, id),
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            FOREIGN KEY (organization_id, approval_request_id) REFERENCES approval_requests (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, po_number),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON purchase_orders (organization_id, status, expected_delivery);
        CREATE INDEX ON purchase_orders (organization_id, supplier_id);
        CREATE INDEX ON purchase_orders USING gist (scope_path);

        CREATE TABLE purchase_order_lines (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL,
            purchase_order_id uuid NOT NULL,
            inventory_item_id uuid NOT NULL,
            quantity          numeric(14,3) NOT NULL CHECK (quantity > 0),
            unit_price        numeric(12,2) NOT NULL CHECK (unit_price >= 0),
            quantity_received numeric(14,3) NOT NULL DEFAULT 0 CHECK (quantity_received >= 0),
            scope_path        ltree NOT NULL,
            FOREIGN KEY (organization_id, purchase_order_id) REFERENCES purchase_orders (organization_id, id),
            FOREIGN KEY (organization_id, inventory_item_id) REFERENCES inventory_items (organization_id, id),
            UNIQUE (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON purchase_order_lines (organization_id, inventory_item_id);

        -- Append-only ledger: quantity_on_hand changes only together with a movement (same transaction).
        CREATE TABLE inventory_movements (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL,
            inventory_item_id   uuid NOT NULL,
            lot_id              uuid,
            movement_type       varchar(10) NOT NULL
                                  CHECK (movement_type IN ('RECEIPT','ISSUE','ADJUSTMENT','TRANSFER','SCRAP')),
            quantity_delta      numeric(14,3) NOT NULL CHECK (quantity_delta <> 0),
            quantity_after      numeric(14,3) NOT NULL CHECK (quantity_after >= 0),
            reference_type      varchar(30),
            reference_id        uuid,
            approval_request_id uuid UNIQUE,
            reason              text,
            occurred_at         timestamptz NOT NULL DEFAULT now(),
            created_by          uuid,
            scope_path          ltree NOT NULL,
            FOREIGN KEY (organization_id, inventory_item_id) REFERENCES inventory_items (organization_id, id),
            FOREIGN KEY (organization_id, lot_id) REFERENCES material_lots (organization_id, id),
            FOREIGN KEY (organization_id, approval_request_id) REFERENCES approval_requests (organization_id, id),
            UNIQUE (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON inventory_movements (organization_id, inventory_item_id, occurred_at DESC);
    """)

    # ------------------------------------------------------------------ production and quality
    op.execute(f"""
        CREATE TABLE production_orders (
            id                 uuid PRIMARY KEY,
            organization_id    uuid NOT NULL,
            order_number       varchar(20) NOT NULL,
            line_id            uuid NOT NULL,
            sku                varchar(40) NOT NULL,
            quantity_planned   integer NOT NULL CHECK (quantity_planned > 0),
            quantity_completed integer NOT NULL DEFAULT 0 CHECK (quantity_completed >= 0),
            planned_start      timestamptz NOT NULL,
            planned_end        timestamptz NOT NULL,
            due_at             timestamptz NOT NULL,
            status             varchar(12) NOT NULL CHECK (status IN
                                 ('PLANNED','RELEASED','IN_PROGRESS','ON_HOLD','COMPLETED','CANCELLED')),
            priority           smallint NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 5),
            scope_path         ltree NOT NULL,          -- the line
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, order_number),
            CHECK (planned_end > planned_start),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON production_orders (organization_id, line_id, planned_start);
        CREATE INDEX ON production_orders (organization_id, status, due_at);
        CREATE INDEX ON production_orders USING gist (scope_path);

        CREATE TABLE production_batches (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL,
            production_order_id uuid NOT NULL,
            line_id             uuid NOT NULL,
            batch_number        varchar(30) NOT NULL,
            started_at          timestamptz NOT NULL,
            ended_at            timestamptz,
            units_produced      integer NOT NULL DEFAULT 0 CHECK (units_produced >= 0),
            units_scrapped      integer NOT NULL DEFAULT 0 CHECK (units_scrapped >= 0),
            scope_path          ltree NOT NULL,
            FOREIGN KEY (organization_id, production_order_id) REFERENCES production_orders (organization_id, id),
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, batch_number),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON production_batches (organization_id, line_id, started_at DESC);

        CREATE TABLE batch_material_lots (
            organization_id uuid NOT NULL,
            batch_id        uuid NOT NULL,
            lot_id          uuid NOT NULL,
            quantity        numeric(14,3) NOT NULL CHECK (quantity > 0),
            PRIMARY KEY (organization_id, batch_id, lot_id),
            FOREIGN KEY (organization_id, batch_id) REFERENCES production_batches (organization_id, id),
            FOREIGN KEY (organization_id, lot_id) REFERENCES material_lots (organization_id, id)
        );
        CREATE INDEX ON batch_material_lots (organization_id, lot_id);

        CREATE TABLE production_metrics (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL,
            line_id          uuid NOT NULL,
            period_start     timestamptz NOT NULL,
            granularity      varchar(5) NOT NULL CHECK (granularity IN ('HOUR','SHIFT','DAY')),
            units_produced   integer NOT NULL CHECK (units_produced >= 0),
            units_target     integer NOT NULL CHECK (units_target >= 0),
            units_scrapped   integer NOT NULL DEFAULT 0 CHECK (units_scrapped >= 0),
            availability     numeric(5,4) CHECK (availability BETWEEN 0 AND 1),
            performance      numeric(5,4) CHECK (performance BETWEEN 0 AND 1),
            quality          numeric(5,4) CHECK (quality BETWEEN 0 AND 1),
            oee              numeric(5,4) CHECK (oee BETWEEN 0 AND 1),
            downtime_minutes integer NOT NULL DEFAULT 0 CHECK (downtime_minutes >= 0),
            computed_at      timestamptz NOT NULL DEFAULT now(),
            scope_path       ltree NOT NULL,
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, line_id, granularity, period_start),   -- idempotent rollups
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON production_metrics (organization_id, line_id, granularity, period_start DESC);
        CREATE INDEX ON production_metrics USING gist (scope_path);

        CREATE TABLE quality_inspections (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL,
            batch_id          uuid NOT NULL,
            line_id           uuid NOT NULL,
            inspector_user_id uuid,
            inspection_type   varchar(12) NOT NULL CHECK (inspection_type IN ('IN_PROCESS','FINAL','INCOMING')),
            sample_size       integer NOT NULL CHECK (sample_size > 0),
            defective_units   integer NOT NULL DEFAULT 0 CHECK (defective_units >= 0),
            result            varchar(11) NOT NULL CHECK (result IN ('PASS','FAIL','CONDITIONAL')),
            inspected_at      timestamptz NOT NULL,
            notes             text,                     -- UNTRUSTED free text
            scope_path        ltree NOT NULL,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, batch_id) REFERENCES production_batches (organization_id, id),
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            FOREIGN KEY (organization_id, inspector_user_id) REFERENCES users (organization_id, id),
            UNIQUE (organization_id, id),
            CHECK (defective_units <= sample_size),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON quality_inspections (organization_id, line_id, inspected_at DESC);
        CREATE INDEX ON quality_inspections USING gist (scope_path);

        CREATE TABLE defects (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            inspection_id   uuid NOT NULL,
            line_id         uuid NOT NULL,
            machine_id      uuid,
            lot_id          uuid,
            defect_code     varchar(20) NOT NULL,
            category        varchar(14) NOT NULL
                              CHECK (category IN ('DIMENSIONAL','SURFACE','MATERIAL','ASSEMBLY','FUNCTIONAL')),
            severity        varchar(8) NOT NULL CHECK (severity IN ('MINOR','MAJOR','CRITICAL')),
            quantity        integer NOT NULL CHECK (quantity > 0),
            notes           text,                       -- UNTRUSTED free text
            detected_at     timestamptz NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now(),
            created_by      uuid,
            scope_path      ltree NOT NULL,
            FOREIGN KEY (organization_id, inspection_id) REFERENCES quality_inspections (organization_id, id),
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, lot_id) REFERENCES material_lots (organization_id, id),
            UNIQUE (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON defects (organization_id, line_id, detected_at DESC);
        CREATE INDEX ON defects (organization_id, machine_id, detected_at DESC);
        CREATE INDEX ON defects (organization_id, lot_id);
        CREATE INDEX ON defects USING gist (scope_path);

        -- Idempotent intake for ERP/MES feeds (doc 05 §2.6): one row per (source, external event id).
        CREATE TABLE integration_events (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL REFERENCES organizations(id),
            source          varchar(10) NOT NULL CHECK (source IN ('ERP','MES')),
            external_id     varchar(100) NOT NULL,
            event_type      varchar(40) NOT NULL,
            payload         jsonb NOT NULL,
            result          jsonb,
            received_at     timestamptz NOT NULL DEFAULT now(),
            UNIQUE (organization_id, source, external_id)
        );
    """)

    # ------------------------------------------------------------------ incidents and approvals
    op.execute("""
        -- Business incidents (quality, supply, production) share the incident lifecycle with equipment ones.
        ALTER TABLE incidents
            ADD COLUMN category varchar(10) NOT NULL DEFAULT 'EQUIPMENT'
                CHECK (category IN ('EQUIPMENT','QUALITY','SUPPLY','PRODUCTION')),
            ADD COLUMN details jsonb NOT NULL DEFAULT '{}';

        -- Requests that do not target a machine name their target; amount drives purchase/adjustment limits.
        ALTER TABLE approval_requests
            ADD COLUMN target_type varchar(20)
                CHECK (target_type IN ('machine','production_order','factory','inventory_item')),
            ADD COLUMN target_id uuid,
            ADD COLUMN amount numeric(14,2) CHECK (amount >= 0),
            -- Rules fixed at submission (e.g. a Plant Manager must be among the approvers, the target's version
            -- the request was made against), so decisions and execution use what the requester saw.
            ADD COLUMN policy jsonb NOT NULL DEFAULT '{}';
        UPDATE approval_requests SET target_type = 'machine', target_id = machine_id WHERE machine_id IS NOT NULL;
        ALTER TABLE approval_requests ADD CONSTRAINT approval_requests_target_check
            CHECK (target_type IS NOT NULL AND target_id IS NOT NULL);
    """)

    for table in TENANT_TABLES:
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {table}
              USING (organization_id = app_current_org())
              WITH CHECK (organization_id = app_current_org());
        """)

    op.execute("""
        GRANT SELECT, INSERT, UPDATE ON suppliers, inventory_items, production_orders, quality_inspections,
            purchase_orders TO fp_app;
        GRANT SELECT, INSERT ON material_lots, purchase_order_lines, inventory_movements, production_batches,
            batch_material_lots, defects, integration_events TO fp_app;
        GRANT SELECT ON production_metrics TO fp_app;
        GRANT UPDATE (result) ON integration_events TO fp_app;
        GRANT UPDATE (ended_at, units_produced, units_scrapped) ON production_batches TO fp_app;
        GRANT UPDATE (quantity_received) ON purchase_order_lines TO fp_app;
        -- Rollups are computed by workers only.
        GRANT INSERT, UPDATE ON production_metrics TO fp_worker;

        -- Periodic workers (rollups) iterate tenants and then work inside each tenant's RLS context. This returns
        -- ids only, never tenant data.
        CREATE FUNCTION tenant_ids() RETURNS SETOF uuid
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            SELECT id FROM organizations WHERE NOT is_platform_operator AND status = 'ACTIVE' ORDER BY id
          $$;
        REVOKE ALL ON FUNCTION tenant_ids() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION tenant_ids() TO fp_worker;
    """)
    sync_catalog(op.get_bind())  # adds the erp_integration service role and the integration resource


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS tenant_ids();
        ALTER TABLE approval_requests DROP CONSTRAINT IF EXISTS approval_requests_target_check,
            DROP COLUMN IF EXISTS target_type, DROP COLUMN IF EXISTS target_id, DROP COLUMN IF EXISTS amount,
            DROP COLUMN IF EXISTS policy;
        ALTER TABLE incidents DROP COLUMN IF EXISTS category, DROP COLUMN IF EXISTS details;
        DROP TABLE IF EXISTS integration_events, defects, quality_inspections, production_metrics,
            batch_material_lots, production_batches, production_orders, inventory_movements, purchase_order_lines,
            purchase_orders, material_lots, inventory_items, suppliers CASCADE;
    """)
