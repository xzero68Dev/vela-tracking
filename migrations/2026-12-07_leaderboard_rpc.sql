-- แต้มสะสม · เพิ่มความเร็ว /leaderboard — ย้ายการรวมแต้มไปทำฝั่ง DB
-- ปัญหาเดิม: endpoint ดึง point_ledger "ทั้งตาราง" มารวมใน Python
--   → ช้าลงเรื่อยๆ เมื่อแถวเยอะ + ติดเพดาน 1000 แถวของ PostgREST (อันดับตลอดกาลไม่ครบ)
-- วิธีแก้: SQL function รวมแต้มต่อ phone9 ให้เสร็จแล้วค่อยส่งกลับ (ใช้ index idx_point_ledger_phone9)
-- ปลอดภัย: เพิ่ม function อย่างเดียว ไม่แตะข้อมูล/ตารางเดิม · re-run ได้ (create or replace)

-- 1) รวมแต้มต่อ phone9 สำหรับจัดอันดับ
--    p_period = 'all'  → ยอดคงเหลือ (ทุก kind: earn − redeem − reverse + adjust)
--    p_period = 'month'→ เฉพาะเดือนนี้ และไม่รวม redeem/adjust (สะท้อน "ปริมาณที่สั่ง")
--    join customers เพื่อเอาชื่อ + public_name_set (จับคู่ด้วยเบอร์ 9 หลักท้าย)
create or replace function vela_leaderboard_totals(p_period text)
returns table(phone9 text, phone text, customer text, points numeric, name_set boolean)
language sql
stable
as $$
  with agg as (
    select
      pl.phone9                                                                   as phone9,
      (array_agg(pl.phone order by pl.order_date desc nulls last))[1]             as phone,
      array_agg(nullif(pl.customer,'') order by pl.order_date desc nulls last)
        filter (where nullif(pl.customer,'') is not null)                         as customer_arr,
      sum(
        case
          when p_period <> 'all' and coalesce(pl.kind,'earn') in ('redeem','adjust') then 0
          else coalesce(pl.points, 0)
        end
      )                                                                           as points
    from point_ledger pl
    where coalesce(pl.phone9,'') <> ''
      and (
        p_period = 'all'
        or pl.order_date::text >= (date_trunc('month', (now() at time zone 'utc'))::date)::text
      )
    group by pl.phone9
  ),
  cust as (
    -- หนึ่งแถวต่อ phone9 จากตาราง customers (เลือกตัวที่ตั้งชื่อเองก่อน)
    select distinct on (right(regexp_replace(coalesce(c.phone,''), '\D','','g'), 9))
      right(regexp_replace(coalesce(c.phone,''), '\D','','g'), 9) as phone9,
      c.name                                                     as name,
      c.display_name                                             as display_name,
      c.public_name_set                                          as public_name_set
    from customers c
    where coalesce(c.phone,'') <> ''
    order by
      right(regexp_replace(coalesce(c.phone,''), '\D','','g'), 9),
      (c.public_name_set is true) desc
  )
  select
    a.phone9,
    a.phone,
    coalesce(cu.name, cu.display_name, a.customer_arr[1], '') as customer,
    a.points,
    coalesce(cu.public_name_set, false)                      as name_set
  from agg a
  left join cust cu on cu.phone9 = a.phone9;
$$;

-- 2) ยอดแต้มคงเหลือตลอดกาลของเบอร์เดียว (เร็ว ใช้ index phone9) — ใช้ตอนโชว์แต้มลูกค้า
create or replace function vela_points_balance(p_phone9 text)
returns numeric
language sql
stable
as $$
  select coalesce(sum(coalesce(points,0)), 0)::numeric
  from point_ledger
  where phone9 = p_phone9;
$$;

grant execute on function vela_leaderboard_totals(text) to anon, authenticated, service_role;
grant execute on function vela_points_balance(text)      to anon, authenticated, service_role;
