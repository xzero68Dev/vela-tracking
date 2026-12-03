-- ============================================================
-- Promo Engine — ระบบโปรโมชันยืดหยุ่น + โปรแรก GWP Cold Drip ลับแล
-- รันก่อนเปิดโปร (Supabase SQL Editor)
-- ============================================================

create table if not exists promotions (
  id uuid primary key default gen_random_uuid(),
  code text unique not null,
  name text not null,
  type text not null check (type in ('gift_with_purchase','tier_discount','free_shipping')),
  active boolean not null default false,
  starts_at timestamptz not null,
  ends_at timestamptz not null,
  channels text[] not null default '{web,line}',
  eligible_skus text[] not null default '{}',   -- SKU ที่นับรวม (ว่าง = ทุก SKU ที่ไม่ใช่ของแถม)
  min_qty int,
  min_subtotal numeric,
  gift_sku text,
  gift_name text,
  gift_qty int default 1,
  gift_stock int,                 -- null = ไม่จำกัด; ลดเมื่อออเดอร์ "ชำระแล้ว"
  gift_unit_cost numeric,
  discount_pct numeric,
  repeat_per_order boolean default false,
  banner_text text,
  nudge_text text,
  unlocked_text text,
  banner_image_url text,
  priority int default 0,
  created_at timestamptz default now()
);

-- ของแถมเก็บแยกใน gift_items (ราคา 0) ไม่ปนกับ items เพื่อไม่ให้ revenue/ส่วนลดเพี้ยน
alter table orders add column if not exists promo_codes text[];
alter table orders add column if not exists gift_items jsonb;
alter table orders add column if not exists gift_consumed_at timestamptz;   -- กันตัดสต็อกซ้ำ

-- เปิด RLS บน promotions แบบไม่มี policy → anon key (ฝังในหน้าเว็บ) แตะตารางนี้ตรงๆ ไม่ได้
-- (กัน gift_stock/gift_unit_cost หลุด + กันแก้โปร) · backend ใช้ service_role → bypass RLS อ่าน/เขียนได้ปกติ
-- frontend อ่านโปรผ่าน endpoint /promotions/active (backend) ไม่ได้ query Supabase ตรง จึงไม่ต้องมี policy
alter table promotions enable row level security;

-- โปรแรก: ซื้อ 1L รวม ≥ 2 ถุง (คละรสได้) แถม Cold Drip ลับแล 200ml × 1
insert into promotions (
  code, name, type, active, starts_at, ends_at, channels,
  eligible_skus, min_qty,
  gift_sku, gift_name, gift_qty, gift_stock, gift_unit_cost,
  banner_text, nudge_text, unlocked_text, priority
) values (
  'GWP-LAPLAE-DEC26',
  'ซื้อ 2 ถุง แถม Cold Drip ลับแล',
  'gift_with_purchase',
  true,
  '2026-12-03 00:00:00+07',
  '2026-12-31 23:59:59+07',
  '{web,line}',
  '{ORIGINAL,DARK,HONEY,FRUITY,NUTTY}',
  2,
  'LAPLAE-CD200',
  'Cold Drip ลับแล 200ml',
  1,
  10,
  20,
  '🎁 ซื้อ 1L ครบ 2 ถุง รับ Cold Drip ลับแล 200ml ฟรี!',
  'เพิ่มอีก {n} ถุง รับ Cold Drip ลับแล 200ml ฟรี 🎁',
  '🎁 ปลดล็อกแล้ว! ได้รับ Cold Drip ลับแล 200ml ฟรี',
  10
)
on conflict (code) do nothing;
