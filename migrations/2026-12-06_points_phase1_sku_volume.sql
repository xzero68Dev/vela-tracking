-- แต้มสะสมรวมช่องทาง เฟส 1 — ตาราง SKU→ml (admin แก้ได้)
-- ปลอดภัย additive: ยังไม่เปลี่ยนการให้แต้มของเดิม (_award_points) — เฟส 2 ค่อยสลับพร้อม backfill
create table if not exists sku_volume (
  sku_key text primary key,   -- SKU เว็บ (เช่น ORIGINAL) หรือ "ชื่อสินค้า|ตัวเลือก" ของ Shopee (normalize lower)
  ml int not null,
  label text,
  created_at timestamptz default now()
);

-- seed SKU เว็บที่รู้ขนาดแล้ว (key = lower-case) · 1L=1000, ขนาดทดลอง/Cold Drip=200
insert into sku_volume (sku_key, ml, label) values
  ('original',     1000, 'Original 1L'),
  ('dark',         1000, 'Dark 1L'),
  ('honey',        1000, 'Honey 1L'),
  ('fruity',       1000, 'Fruity 1L'),
  ('nutty',        1000, 'Nutty 1L'),
  ('laplae-winey', 1000, 'Lap Lae Winey 1L'),
  ('original-200',  200, 'Original 200ml'),
  ('dark-200',      200, 'Dark 200ml'),
  ('kyoho',         200, 'Kyoho Cold Drip 200ml'),
  ('gesha',         200, 'Gesha Cold Drip 200ml'),
  ('laplae-cd200',  200, 'Cold Drip ลับแล 200ml (ของแถม)')
on conflict (sku_key) do nothing;

-- เปิด RLS แบบไม่มี policy → anon key แตะตารางนี้ตรงๆ ไม่ได้
-- backend ใช้ service_role (bypass RLS) อ่าน/เขียนได้ปกติ · หน้าเว็บไม่ได้ query sku_volume ตรง
alter table sku_volume enable row level security;
