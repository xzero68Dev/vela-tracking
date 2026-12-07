-- แต้มสะสม เฟส 2 · สเต็ป 1 — อัปเกรด point_ledger ให้รองรับ แลก/หักคืน/ปรับมือ
-- ปลอดภัยสุด: เพิ่มคอลัมน์ + trigger เท่านั้น · ไม่แตะ unique(order_id) เดิม · ไม่ต้องแก้โค้ด
-- (แถว reverse/redeem/adjust ของเฟส 2 จะใช้ order_id แบบมี prefix เช่น 'rev-<id>' กันชน unique เดิม)

-- 1) ประเภทของแถว ledger · default 'earn' → แถว earn เดิม/ใหม่ได้ค่าเองโดยไม่ต้องแก้โค้ด
alter table point_ledger add column if not exists kind text not null default 'earn';

-- 2) เบอร์ 9 หลักท้าย (identity รวมเว็บ+Shopee ตามสเปก)
alter table point_ledger add column if not exists phone9 text;

-- 2.1) เหตุผล/หมายเหตุ (ใช้ตอน reverse/adjust — บังคับใส่เหตุผลตอนปรับมือ)
alter table point_ledger add column if not exists note text;

-- 3) backfill แถวเดิม
update point_ledger set kind = 'earn' where kind is null;
update point_ledger
   set phone9 = right(regexp_replace(coalesce(phone,''), '\D', '', 'g'), 9)
 where phone9 is null and phone is not null and phone <> '';

-- 4) trigger เติม phone9 อัตโนมัติทุก insert/update (ทั้ง earn เดิมและแถวใหม่) — ไม่ต้องแก้โค้ด backend
create or replace function vela_point_ledger_phone9() returns trigger as $$
begin
  if (new.phone9 is null or new.phone9 = '') and new.phone is not null then
    new.phone9 := right(regexp_replace(new.phone, '\D', '', 'g'), 9);
  end if;
  return new;
end;
$$ language plpgsql;

drop trigger if exists trg_point_ledger_phone9 on point_ledger;
create trigger trg_point_ledger_phone9
  before insert or update on point_ledger
  for each row execute function vela_point_ledger_phone9();

create index if not exists idx_point_ledger_phone9 on point_ledger (phone9);
create index if not exists idx_point_ledger_kind   on point_ledger (kind);
