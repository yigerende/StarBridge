-- Operational switches are separate from menu visibility.
CREATE TABLE IF NOT EXISTS service_controls (
 business text PRIMARY KEY CHECK (business IN ('registration','subscription','refund')),
 enabled boolean NOT NULL DEFAULT true,
 stopping boolean NOT NULL DEFAULT false,
 updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE service_controls ADD COLUMN IF NOT EXISTS last_closed_at timestamptz;
INSERT INTO service_controls(business) VALUES ('registration'),('subscription'),('refund') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS service_stops (
 business text NOT NULL, order_id text NOT NULL, stopped_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(business,order_id)
);
CREATE OR REPLACE FUNCTION service_admission_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE open boolean;
BEGIN
 SELECT enabled INTO open FROM service_controls WHERE business=TG_ARGV[0] FOR SHARE;
 IF open IS DISTINCT FROM true THEN RAISE EXCEPTION 'SERVICE_CLOSED: %', TG_ARGV[0] USING ERRCODE='55000'; END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION service_terminal_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF EXISTS(SELECT 1 FROM service_stops WHERE business=TG_ARGV[0] AND order_id=OLD.id)
    AND OLD.status IN ('cancelled','failed','partial','review','succeeded','completed')
    AND NEW.status IS DISTINCT FROM OLD.status AND NEW.status NOT IN ('cancelled','failed') THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS service_admission ON orders;
CREATE TRIGGER service_admission BEFORE INSERT ON orders FOR EACH ROW EXECUTE FUNCTION service_admission_guard('subscription');
DROP TRIGGER IF EXISTS service_admission ON refunds;
CREATE TRIGGER service_admission BEFORE INSERT ON refunds FOR EACH ROW EXECUTE FUNCTION service_admission_guard('refund');
DROP TRIGGER IF EXISTS service_admission ON renewal_tasks;
CREATE TRIGGER service_admission BEFORE INSERT ON renewal_tasks FOR EACH ROW EXECUTE FUNCTION service_admission_guard('subscription');
DROP TRIGGER IF EXISTS service_terminal ON orders;
CREATE TRIGGER service_terminal BEFORE UPDATE ON orders FOR EACH ROW EXECUTE FUNCTION service_terminal_guard('subscription');
DROP TRIGGER IF EXISTS service_terminal ON refunds;
CREATE TRIGGER service_terminal BEFORE UPDATE ON refunds FOR EACH ROW EXECUTE FUNCTION service_terminal_guard('refund');
CREATE OR REPLACE FUNCTION service_charge_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.kind='charge' AND (
  (NEW.refund_order_id IS NOT NULL AND NOT (SELECT enabled FROM service_controls WHERE business='refund'))
  OR (NEW.order_id IS NOT NULL AND NOT (SELECT enabled FROM service_controls WHERE business='subscription'))
  OR (NEW.registration_order_id IS NOT NULL AND NOT (SELECT enabled FROM service_controls WHERE business='registration'))
  OR   EXISTS(SELECT 1 FROM service_stops WHERE business='refund' AND order_id=NEW.refund_order_id)
  OR EXISTS(SELECT 1 FROM service_stops WHERE business='subscription' AND order_id=NEW.order_id)
  OR EXISTS(SELECT 1 FROM service_stops WHERE business='registration' AND order_id=NEW.registration_order_id))
 THEN RAISE EXCEPTION 'Stopped order cannot be charged' USING ERRCODE='55000'; END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS service_charge ON ledger;
CREATE TRIGGER service_charge BEFORE INSERT ON ledger FOR EACH ROW EXECUTE FUNCTION service_charge_guard();

DO $guards$ BEGIN
 IF to_regclass('platform_orders') IS NOT NULL THEN
  DROP TRIGGER IF EXISTS service_admission ON platform_orders;
  CREATE TRIGGER service_admission BEFORE INSERT ON platform_orders FOR EACH ROW EXECUTE FUNCTION service_admission_guard('registration');
  DROP TRIGGER IF EXISTS service_terminal ON platform_orders;
  CREATE TRIGGER service_terminal BEFORE UPDATE ON platform_orders FOR EACH ROW EXECUTE FUNCTION service_terminal_guard('registration');
 END IF;
END $guards$;

DROP TRIGGER IF EXISTS service_terminal ON renewal_tasks;
CREATE TRIGGER service_terminal BEFORE UPDATE ON renewal_tasks FOR EACH ROW EXECUTE FUNCTION service_terminal_guard('subscription');
