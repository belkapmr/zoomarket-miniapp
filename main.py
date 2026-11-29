return {"items": docs}


@app.post("/api/ads")
def create_ad(ad: AdCreate, x_telegram_init_data: str = Header(default="")):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    title = ad.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")

    tg_uid = str(tg_user.get("id") or "")
    tg_uname = str(tg_user.get("username") or "").lstrip("@")
    full_name = " ".join(
        part for part in [tg_user.get("first_name"), tg_user.get("last_name")] if part
    ).strip()

    stock_val = max(0, int(ad.stock)) if ad.stock is not None else 1
    threshold_val = max(0, int(ad.low_stock_threshold)) if ad.low_stock_threshold is not None else 2
    owner_id = (ad.owner_id or ad.seller_id or tg_uid).strip() or tg_uid
    owner_username = (ad.owner_username or ad.seller_username or tg_uname).lstrip("@").strip()
    seller_name = (ad.seller_name or ad.shop_name or full_name or "Мастер / Продавец").strip()
    resolved_is_shop = bool(ad.is_shop) or infer_is_shop({
        "is_shop": ad.is_shop,
        "shop_id": ad.shop_id,
        "shop_name": ad.shop_name,
        "seller_name": seller_name,
        "author_name": full_name,
        "title": title,
        "description": ad.description,
        "category": ad.category,
        "kind": ad.kind,
    })

    doc_data: Dict[str, Any] = {
        "kind": ad.kind,
        "title": title,
        "category": ad.category,
        "price": format_price_string(ad.price, ad.currency),
        "currency": ad.currency,
        "stock": stock_val,
        "low_stock_threshold": threshold_val,
        "city": ad.city.strip(),
        "description": ad.description.strip(),
        "phone": ad.phone.strip(),
        "contact": ad.contact,
        "photos": (ad.photos or [])[:3],
        "is_urgent": bool(ad.is_urgent),
        "urgent_type": (ad.urgent_type or "").strip(),
        "is_lost_found": bool(ad.is_lost_found),
        "lost_found_status": (ad.lost_found_status or "").strip(),
        "lost_found_area": (ad.lost_found_area or "").strip(),
        "lost_found_marks": (ad.lost_found_marks or "").strip(),
        "is_shop": resolved_is_shop,
        "shop_id": (ad.shop_id or (tg_uid if resolved_is_shop else "")),
        "shop_name": (ad.shop_name or seller_name) if resolved_is_shop else "",
        "is_grooming": bool(ad.is_grooming),
        "grooming_dates": ad.grooming_dates or [],
        "grooming_times": ad.grooming_times or [],
        "grooming_schedule_by_date": ad.grooming_schedule_by_date or {},
        "is_vet": bool(ad.is_vet),
        "vet_dates": ad.vet_dates or [],
        "vet_times": ad.vet_times or [],
        "vet_schedule_by_date": ad.vet_schedule_by_date or {},
        "is_zoo": bool(ad.is_zoo) or ("зоопарк" in f"{ad.category} {ad.kind} {title}".lower()),
        "zoo_name": (ad.zoo_name or seller_name).strip(),
        "zoo_animals": (ad.zoo_animals or "").strip(),
        "zoo_hours": (ad.zoo_hours or "").strip(),
        "zoo_ticket_price": (ad.zoo_ticket_price or "").strip(),
        "owner_id": owner_id,
        "owner_username": owner_username,
        "seller_id": (ad.seller_id or tg_uid),
        "seller_name": seller_name,
        "seller_username": owner_username,
        "author_id": tg_user.get("id"),
        "author_name": full_name,
        "author_username": tg_uname,
        "is_verified": is_user_verified(owner_id),
        "is_hidden": False,
        "status": "approved",
        "created_at": iso_now(),
    }

    _, ref = db.collection("ads").add(doc_data)
    award_referral_activation(tg_uid, tg_uname, full_name)
    created = doc_data | {"id": ref.id}
    return {"id": ref.id, "status": "approved", "item": created}


@app.patch("/api/ads/{ad_id}")
def update_ad(
    ad_id: str,
    payload: AdUpdate = Body(...),
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = tg_user.get("id")

    doc_ref = db.collection("ads").document(ad_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Ad not found")

    data = snap.to_dict() or {}
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()
    owner_ids = {
        str(data.get("author_id") or "").strip(),
        str(data.get("owner_id") or "").strip(),
        str(data.get("seller_id") or "").strip(),
        str(data.get("user_id") or "").strip(),
    }
    owner_unames = {
        str(data.get("author_username") or "").lstrip("@").strip().lower(),
        str(data.get("owner_username") or "").lstrip("@").strip().lower(),
        str(data.get("seller_username") or "").lstrip("@").strip().lower(),
    }
    if str(user_id) not in owner_ids and (not uname or uname not in owner_unames):
        raise HTTPException(status_code=403, detail="Forbidden: not the author")

    updates: Dict[str, Any] = {}
    if payload.kind is not None:
        updates["kind"] = payload.kind
    if payload.title is not None:
        clean_title = payload.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="Title is required")
        updates["title"] = clean_title
    if payload.category is not None:
        updates["category"] = payload.category
    if payload.currency is not None:
        updates["currency"] = payload.currency
    if payload.stock is not None:
        updates["stock"] = max(0, int(payload.stock))
    if payload.low_stock_threshold is not None:
        updates["low_stock_threshold"] = max(0, int(payload.low_stock_threshold))
    if payload.city is not None:
        updates["city"] = payload.city.strip()
    if payload.description is not None:
        updates["description"] = payload.description.strip()
    if payload.phone is not None:
        updates["phone"] = payload.phone.strip()
    if payload.contact is not None:
        updates["contact"] = payload.contact
    if payload.photos is not None:
        updates["photos"] = payload.photos[:3]
    if payload.is_urgent is not None:
        updates["is_urgent"] = bool(payload.is_urgent)
    if payload.urgent_type is not None:
        updates["urgent_type"] = payload.urgent_type.strip()
    if payload.is_lost_found is not None:
        updates["is_lost_found"] = bool(payload.is_lost_found)
    if payload.lost_found_status is not None:
        updates["lost_found_status"] = payload.lost_found_status.strip()
    if payload.lost_found_area is not None:
        updates["lost_found_area"] = payload.lost_found_area.strip()
    if payload.lost_found_marks is not None:
        updates["lost_found_marks"] = payload.lost_found_marks.strip()
    if payload.is_hidden is not None:
        updates["is_hidden"] = bool(payload.is_hidden)
        if payload.status is None:
            updates["status"] = "hidden" if payload.is_hidden else "approved"
