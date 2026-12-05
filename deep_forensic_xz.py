def send_gmail_alert(ts_str, changes):
    if not changes:
        log("[INFO] Nessuna variazione Aeroitalia: nessuna mail inviata.")
        return

    # Include variazioni QSR + qualsiasi cambio stato stazioni (es. BOZZA -> ATTIVA)
    alert_changes = []
    for row in changes:
        _, tipo, target, old_v, new_v = row
        tipo_u = str(tipo).upper()
        old_u = str(old_v).upper()
        new_u = str(new_v).upper()

        is_station_transition = (
            any(tag in tipo_u for tag in ("STN", "STATION", "WATCH", "RADAR"))
            or "BOZZA" in old_u
            or "BOZZA" in new_u
            or "ATTIVA" in old_u
            or "ATTIVA" in new_u
        )
        is_qsr_change = "QSR" in str(target).upper() or "QSR" in tipo_u

        if is_station_transition or is_qsr_change:
            alert_changes.append(row)

    if not alert_changes:
        log("[INFO] Nessuna variazione rilevante (QSR o BOZZA/ATTIVA): nessuna mail inviata.")
        return

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        log("[WARN] GMAIL_APP_PASSWORD non impostata nei Secrets di GitHub.")
        return

    # Evidenzia subito nell'oggetto se c'è un passaggio a ATTIVA
    has_activation = any(
        "BOZZA" in str(r[3]).upper() and "ATTIVA" in str(r[4]).upper()
        for r in alert_changes
    )
    prefix = "[!!! ATTIVAZIONE AEROITALIA !!!]" if has_activation else "[ALERT AEROITALIA QSR]"
    subject = f"{prefix} {len(alert_changes)} variazioni rilevate - {ts_str}"

    lines = [
        f"Rilevate {len(alert_changes)} variazioni Aeroitalia alle {ts_str}:",
        "",
    ]
    for _, tipo, target, old_v, new_v in alert_changes:
        lines.append(f"- [{tipo}] {target}: {old_v} -> {new_v}")

    msg = MIMEMultipart()
    msg["From"] = ALERT_EMAIL
    msg["To"] = ALERT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText("\n".join(lines), "plain", "utf-8"))

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(ALERT_EMAIL, app_password)
            server.send_message(msg)
        log(f"[OK] Mail inviata a {ALERT_EMAIL} ({len(alert_changes)} variazioni).")
    except Exception as e:
        log(f"[WARN] Errore invio mail Gmail: {e}")
