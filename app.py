import streamlit as st
import pandas as pd
import json
import re
import holidays
import tempfile
import os
import google.generativeai as genai
from datetime import datetime

st.set_page_config(page_title="Invoice Auditor Pro", layout="wide")
st.title("🧾 Mirae")

# --- 🔒 API KEY SECURE LOAD ---
api_key = st.secrets.get("GEMINI_API_KEY", "")

if not api_key:
    st.sidebar.warning("API Key not found in Streamlit Secrets.")
    api_key = st.sidebar.text_input("Enter Gemini API Key to continue:", type="password")

# --- 📁 FILE UPLOADER ---
st.markdown("---")
uploaded_file = st.file_uploader("Upload Invoice (PDF or Image)", type=['pdf', 'png', 'jpg', 'jpeg'])

# --- 🧠 THE PROD AI PROMPT ---
SYSTEM_PROMPT = """
Task: You are a strict data extraction OCR tool. I have uploaded a scanned document. 
Important Note: This document has been physically redacted for privacy using white correction fluid. Completely ignore these blank spaces and focus ONLY on the visible text.

CRITICAL RULE: DO NOT calculate, infer, or guess any numbers. Extract ONLY the exact numbers physically printed on the page. If a value is listed as 0.00, $0, or is blank, output 0.0.

Extract the data and return ONLY a valid JSON object matching this exact structure:

1. "summary_rows": The main grid of billed services. List of objects with:
- "date" (format DD/MM/YYYY)
- "service" (string description of the line item exactly as printed)
- "price" (float, unit price)
- "qty" (float, quantity/hours billed)
- "subtotal" (float, total for that line)

2. "timesheet_hours": The physical timesheet logs usually attached behind the invoice. 
CRITICAL LAYOUT RULE: Look for the column header "TIME". Directly underneath it, you will find "START" and "FINISH". Extract the times associated with those columns.
List of objects with:
- "date" (format DD/MM/YYYY)
- "worker" (string, name or ID of the carer)
- "start_time" (string, exact start time e.g., "09:00 AM" or "14:00". Output "" if blank)
- "finish_time" (string, exact finish time e.g., "01:00 PM" or "17:00". Output "" if blank)
- "written_hours" (float, total hours manually written/logged for that shift. Output 0.0 if blank)

3. "third_party_totals": Physical third-party receipts/reimbursements attached (e.g., Pharmacy, Uber). 
CRITICAL RULE: DO NOT extract handwritten dollar amounts or notes found on the timesheets. ONLY extract totals from official, separate printed vendor receipts.
List of objects with:
- "date" (format DD/MM/YYYY of the receipt)
- "vendor" (string, name of the store/service)
- "amount" (float, the base amount of the receipt, exactly as printed)

4. "invoice_totals": Final summary figures at the bottom of the main invoice page. Object with:
- "item_total" (float, subtotal before tax)
- "gst" (float, exact tax amount printed)
- "total_due" (float, exact final grand total printed)

5. "client_state": Look for the specific address belonging to the client receiving the care. It is often explicitly labeled with "Address". CRITICAL: Ignore the vendor's billing address and your company's address. Extract ONLY the 2 or 3 letter Australian state abbreviation for the client (e.g., "NSW", "VIC", "QLD").
"""

# --- 🚗 DIRECT TRANSPORT HELPERS ---
TRANSPORT_KEYWORDS = ("TRANSPORT", "TRIP", "TRAVEL", "KM")

DIRECT_TRANSPORT_RULES = {
    "<10km": {
        "deduct_hours": 0.25,
        "rates": {"Standard": 28.00, "Saturday": 37.00, "Sunday": 43.00, "Public Hol": 70.00},
    },
    "11-20km": {
        "deduct_hours": 0.25,
        "rates": {"Standard": 40.00, "Saturday": 53.00, "Sunday": 75.00, "Public Hol": 90.00},
    },
    "21-30km": {
        "deduct_hours": 0.50,
        "rates": {"Standard": 72.50, "Saturday": 89.00, "Sunday": 110.00, "Public Hol": 133.00},
    },
}


def is_transport_service(service_text: str) -> bool:
    s = str(service_text).upper()
    return any(k in s for k in TRANSPORT_KEYWORDS)


def get_transport_tier(service_text: str) -> str:
    """Detect one-way distance tier from line item text; defaults to '<10km'."""
    s = str(service_text).lower().replace("–", "-").replace("—", "-")
    if re.search(r"21\s*-\s*30\s*km", s):
        return "21-30km"
    if re.search(r"11\s*-\s*20\s*km", s):
        return "11-20km"
    if re.search(r"<\s*10\s*km|under\s*10\s*km|0\s*-\s*10\s*km", s):
        return "<10km"
    return "<10km"


if uploaded_file and api_key:
    genai.configure(api_key=api_key)

    # --- 🧠 PREVENT AI RE-RUNS ---
    if "current_file" not in st.session_state or st.session_state.current_file != uploaded_file.name:

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp_file:
            tmp_file.write(uploaded_file.getvalue())
            tmp_file_path = tmp_file.name

        with st.spinner("🤖 AI is reading the invoice and timesheets... (This only happens once per file!)"):
            try:
                gemini_file = genai.upload_file(tmp_file_path)
                model = genai.GenerativeModel(
                    model_name='gemini-2.5-flash',
                    generation_config={"response_mime_type": "application/json"}
                )
                response = model.generate_content([gemini_file, SYSTEM_PROMPT])

                # Save data to memory
                st.session_state.extracted_data = json.loads(response.text)
                st.session_state.current_file = uploaded_file.name

                os.remove(tmp_file_path)
                genai.delete_file(gemini_file.name)
                st.toast("Extraction Complete!", icon="✅")

            except Exception as e:
                st.error(f"An error occurred during AI processing: {e}")
                st.stop()

    data = st.session_state.extracted_data

    # --- 🗓️ DYNAMIC HOLIDAY LOGIC ---
    client_state = data.get("client_state", "NSW").upper()
    valid_states = ["NSW", "VIC", "QLD", "WA", "SA", "TAS", "ACT", "NT"]
    if client_state not in valid_states:
        client_state = "NSW"

    state_holidays = holidays.AU(subdiv=client_state)

    def get_day_type(date_str):
        try:
            dt = pd.to_datetime(date_str, format="%d/%m/%Y")
            if dt in state_holidays:
                return "Public Hol"
            if dt.weekday() == 5:
                return "Saturday"
            if dt.weekday() == 6:
                return "Sunday"
            return "Standard"
        except Exception:
            return "Unknown"

    # --- ⚙️ LIVE MASTER RATE MAPPING (CSV DATABASE) ---
    st.markdown("---")
    st.subheader("📖 Master Rate Dictionary")
    st.write("Add new vendor keywords or update rates here. **To delete a row:** click the grey box on the far left of the row, then press Delete on your keyboard.")

    RATE_FILE = "master_rates_mirae_transport.csv"

    if not os.path.exists(RATE_FILE):
        initial_data = {
            "Keywords (Comma Separated)": [
                "MANAGEMENT, CARE MGT",
                "SOCIAL, SUPPORT",
                "PERSONAL, PC",
                "DOMESTIC, CLEANING, LAUNDRY, RESPITE, MEAL",
                "TRANSPORT <10KM",
                "TRANSPORT 11-20KM",
                "TRANSPORT 21-30KM"
            ],
            "Standard": [130.00, 86.00, 86.00, 86.00, 28.00, 40.00, 72.50],
            "Saturday": [182.00, 120.40, 120.40, 120.40, 37.00, 53.00, 89.00],
            "Sunday": [221.00, 146.20, 146.20, 146.20, 43.00, 75.00, 110.00],
            "Public Hol": [286.00, 189.20, 189.20, 189.20, 70.00, 90.00, 133.00]
        }
        pd.DataFrame(initial_data).to_csv(RATE_FILE, index=False)

    if "master_rates_df" not in st.session_state:
        st.session_state.master_rates_df = pd.read_csv(RATE_FILE)

    edited_rates_df = st.data_editor(
        st.session_state.master_rates_df,
        num_rows="dynamic",
        use_container_width=True,
        hide_index=True,
        key="master_rate_editor"
    )

    if not edited_rates_df.equals(st.session_state.master_rates_df):
        edited_rates_df.to_csv(RATE_FILE, index=False)
        st.session_state.master_rates_df = edited_rates_df
        st.rerun()

    def get_expected_rate(service, day_type):
        service_str = str(service).upper()
        day_col = day_type if day_type in ("Saturday", "Sunday", "Public Hol") else "Standard"

        # 1. Direct Transport distance-based lookup
        if is_transport_service(service_str):
            tier = get_transport_tier(service_str)
            tier_tag = tier.upper()
            for _, row in edited_rates_df.iterrows():
                raw_keywords = str(row.get("Keywords (Comma Separated)", "")).upper()
                if "TRANSPORT" in raw_keywords and tier_tag in raw_keywords.replace(" ", ""):
                    return float(row[day_col])
            return DIRECT_TRANSPORT_RULES[tier]["rates"][day_col]

        # 2. Standard care service keyword lookup
        for _, row in edited_rates_df.iterrows():
            raw_keywords = str(row.get("Keywords (Comma Separated)", ""))
            if raw_keywords.strip() == "" or raw_keywords.upper() == "NAN":
                continue

            keywords = [k.strip().upper() for k in raw_keywords.split(",")]
            if any(k in service_str for k in keywords if k):
                return float(row[day_col])
        return None

    # --- 🎨 STYLING FUNCTIONS ---
    def style_day_type(val):
        if val == 'Public Hol':
            return 'background-color: #ffcccc; color: #990000;'
        elif val == 'Sunday':
            return 'background-color: #ffe6cc; color: #cc6600;'
        elif val == 'Saturday':
            return 'background-color: #ffffcc; color: #999900;'
        return ''

    def style_variance(val):
        if pd.isna(val):
            return ''
        if val > 0:
            return 'background-color: #ffcccc; color: #990000; font-weight: bold;'
        elif val < 0:
            return 'background-color: #ffffcc; color: #999900; font-weight: bold;'
        return 'color: green;'

    # --- ⚙️ PROCESSING CARE & TRANSPORT DATA ---
    df = pd.DataFrame(data.get("summary_rows", []))

    if not df.empty:
        df_care = df[~df['service'].str.contains('PHARMACY|SURCHARGE|REIMBURSEMENT|UBER', case=False, na=False)].copy()

        df_care["Day Type"] = df_care["date"].apply(get_day_type)
        df_care["Calculated Rate"] = df_care.apply(lambda row: get_expected_rate(row["service"], row["Day Type"]), axis=1)

        df_care["Calculated Subtotal (Truth)"] = df_care["Calculated Rate"] * df_care["qty"]

        df_care["Rate Match"] = df_care.apply(
            lambda row: "✅" if pd.notna(row["Calculated Rate"]) and abs(row["price"] - row["Calculated Rate"]) <= 0.05 else "❌",
            axis=1
        )
        df_care["Subtotal Match"] = df_care.apply(
            lambda row: "✅" if pd.notna(row["Calculated Subtotal (Truth)"]) and abs(row["subtotal"] - row["Calculated Subtotal (Truth)"]) <= 0.05 else "❌",
            axis=1
        )

        display_care_df = df_care[["date", "service", "Day Type", "Calculated Rate", "price", "Rate Match", "qty", "Calculated Subtotal (Truth)", "subtotal", "Subtotal Match"]]
        display_care_df = display_care_df.rename(columns={
            "date": "Service Date",
            "service": "Service",
            "price": "Extracted Rate (Summary)",
            "qty": "Extracted Qty",
            "subtotal": "Extracted Subtotal (Summary)"
        })
        styled_care_df = display_care_df.style.map(style_day_type, subset=['Day Type'])

        tp_data_list = data.get("third_party_totals", [])
        receipts_df = pd.DataFrame(tp_data_list)
        true_tp_base = 0.0
        true_tp_surcharge = 0.0

        if not receipts_df.empty:
            receipts_df["Calculated Base"] = pd.to_numeric(receipts_df["amount"], errors='coerce').fillna(0)
            receipts_df["Calculated Surcharge"] = receipts_df["Calculated Base"] * 0.10
            true_tp_base = receipts_df["Calculated Base"].sum()
            true_tp_surcharge = receipts_df["Calculated Surcharge"].sum()

        # ---------------------------------------------------------
        # SECTION 1: FORENSIC TOTALS
        # ---------------------------------------------------------
        st.header("📊 1. Forensic Invoice Totals (Source of Truth)")
        st.write("This table reconstructs the entire invoice using ONLY your master rate mapping, physical receipt evidence, and strict 10% GST on care services.")

        inv_totals = data.get("invoice_totals", {})
        ext_item_total = inv_totals.get("item_total", 0.0)
        ext_gst = inv_totals.get("gst", 0.0)
        ext_grand = inv_totals.get("total_due", 0.0)

        true_care_total = df_care["Calculated Subtotal (Truth)"].sum(skipna=True)
        true_item_total = true_care_total + true_tp_base + true_tp_surcharge
        true_gst = true_care_total * 0.10
        true_grand_total = true_item_total + true_gst

        variance = ext_grand - true_grand_total

        totals_data = {
            "Metric": ["Item Total", "GST", "Grand Total"],
            "Vendor Claimed (Invoice)": [f"${ext_item_total:.2f}", f"${ext_gst:.2f}", f"${ext_grand:.2f}"],
            "Audited Truth (Master Rates & Receipts)": [f"${true_item_total:.2f}", f"${true_gst:.2f}", f"${true_grand_total:.2f}"],
            "Status": [
                "✅ Match" if abs(ext_item_total - true_item_total) <= 0.05 else "❌ Mismatch",
                "✅ Match" if abs(ext_gst - true_gst) <= 0.05 else "❌ Mismatch",
                "✅ Match" if abs(ext_grand - true_grand_total) <= 0.05 else f"🚨 OVERCHARGED by ${variance:.2f}" if variance > 0.05 else f"⚠️ UNDERCHARGED by ${abs(variance):.2f}"
            ]
        }
        st.table(pd.DataFrame(totals_data).set_index("Metric"))
        st.markdown("---")

        # ---------------------------------------------------------
        # SECTION 2: CARE SERVICES & RATES
        # ---------------------------------------------------------
        st.header("🗓️ 2. Care Services & Rate Audit")
        st.write("Cross-checking rates (including distance-based Direct Transport) and ensuring the line-item math (`Rate` × `Qty`) equals the printed subtotal.")
        st.dataframe(styled_care_df, use_container_width=True, hide_index=True)
        st.markdown("---")

        # ---------------------------------------------------------
        # SECTION 3: TIMESHEET RECONCILIATION (WITH TIME MATH)
        # ---------------------------------------------------------
        st.header("⏱️ 3. Timesheet Reconciliation (Start/Finish Truth)")
        st.write("The app calculates exact hours based on Start/Finish times and applies the Direct Transport rule (`Service Hours - (trips × travel deduction) + trips`). **If a time is misread, edit it below and the math will instantly update!**")

        # Initialize timesheet data
        if "timesheet_df" not in st.session_state or st.session_state.get("ts_file") != uploaded_file.name:
            raw_ts = data.get("timesheet_hours", [])
            st.session_state.timesheet_df = pd.DataFrame(raw_ts)
            st.session_state.ts_file = uploaded_file.name

        if not st.session_state.timesheet_df.empty:

            # Ensure all columns exist even if the AI missed one
            for col in ["date", "worker", "start_time", "finish_time", "written_hours"]:
                if col not in st.session_state.timesheet_df.columns:
                    st.session_state.timesheet_df[col] = "" if "time" in col or col in ["date", "worker"] else 0.0

            # Provide the editable grid for the raw data
            edited_ts_df = st.data_editor(
                st.session_state.timesheet_df[["date", "worker", "start_time", "finish_time", "written_hours"]],
                num_rows="dynamic",
                use_container_width=True,
                hide_index=True,
                key="timesheet_editor"
            )

            st.session_state.timesheet_df = edited_ts_df

            # The Python math brain that calculates the absolute truth
            def calc_true_hours(row):
                try:
                    start_str = str(row.get('start_time', '')).strip()
                    finish_str = str(row.get('finish_time', '')).strip()
                    if not start_str or not finish_str:
                        return float(row.get('written_hours', 0.0))

                    # Prepend a dummy date so Python's time logic doesn't freak out
                    dummy_date = "2000-01-01 "
                    start = pd.to_datetime(dummy_date + start_str)
                    finish = pd.to_datetime(dummy_date + finish_str)

                    # --- 🧠 SMART AM/PM COMMON SENSE FIX ---
                    if finish < start:
                        test_finish = finish + pd.Timedelta(hours=12)
                        test_hours = (test_finish - start).total_seconds() / 3600.0
                        if 0 < test_hours <= 10:
                            finish = test_finish
                        else:
                            finish += pd.Timedelta(days=1)

                    return round((finish - start).total_seconds() / 3600.0, 2)
                except Exception:
                    return float(row.get('written_hours', 0.0))

            edited_ts_df["Calculated Truth (Hours)"] = edited_ts_df.apply(calc_true_hours, axis=1)

            # Flag bad worker math
            edited_ts_df["Worker Math Flag"] = edited_ts_df.apply(
                lambda r: "🚨 Bad Math" if pd.notna(r["Calculated Truth (Hours)"]) and pd.notna(r.get("written_hours")) and abs(r["Calculated Truth (Hours)"] - float(r.get("written_hours", 0))) > 0.05 else "✅ OK",
                axis=1
            )

            # Show the internal timesheet check
            st.write("🔍 **Internal Timesheet Check:** Did the worker calculate their own shift correctly?")
            display_ts = edited_ts_df[["date", "worker", "start_time", "finish_time", "Calculated Truth (Hours)", "written_hours", "Worker Math Flag"]]
            st.dataframe(
                display_ts.style.map(
                    lambda v: 'background-color: #ffcccc; color: #990000; font-weight: bold;' if v == '🚨 Bad Math' else '',
                    subset=['Worker Math Flag']
                ),
                use_container_width=True,
                hide_index=True
            )

            # Sum all billed quantities (support + transport) per date from summary rows
            daily_extracted = (
                df_care.groupby("date")["qty"]
                .sum()
                .reset_index()
                .rename(columns={"date": "Date", "qty": "Billed Hours (Invoice)"})
            )

            # Compute daily transport trips and travel deductions
            df_care["is_transport"] = df_care["service"].apply(is_transport_service)
            df_care["transport_trips"] = df_care.apply(
                lambda r: float(pd.to_numeric(r["qty"], errors="coerce") or 0.0) if r["is_transport"] else 0.0,
                axis=1
            )
            df_care["transport_deduction"] = df_care.apply(
                lambda r: DIRECT_TRANSPORT_RULES[get_transport_tier(r["service"])]["deduct_hours"] * r["transport_trips"]
                if r["is_transport"] else 0.0,
                axis=1
            )

            daily_transport = (
                df_care.groupby("date")[["transport_trips", "transport_deduction"]]
                .sum()
                .reset_index()
                .rename(columns={
                    "date": "Date",
                    "transport_trips": "Transport Trips",
                    "transport_deduction": "Transport Deducted (Hrs)"
                })
            )

            # Total service hours logged on timesheet
            daily_calculated = (
                edited_ts_df.groupby("date")["Calculated Truth (Hours)"]
                .sum()
                .reset_index()
                .rename(columns={"date": "Date", "Calculated Truth (Hours)": "Service Hours (Timesheet)"})
            )

            recon_df = (
                daily_extracted
                .merge(daily_calculated, on="Date", how="outer")
                .merge(daily_transport, on="Date", how="outer")
                .fillna(0.0)
            )

            # Check if deducted transport hours exceed service hours
            net_service_before_trips = recon_df["Service Hours (Timesheet)"] - recon_df["Transport Deducted (Hrs)"]
            recon_df["transport_exceeds_service"] = net_service_before_trips < -1e-6

            # Justified Hours = Service Hours - (trips * deduction) + trips
            recon_df["Justified Hours"] = (net_service_before_trips + recon_df["Transport Trips"]).round(2)

            # Compare Billed Hours against Justified Hours
            recon_df["Variance"] = (recon_df["Billed Hours (Invoice)"] - recon_df["Justified Hours"]).round(2)

            def get_timesheet_status(row):
                if row["transport_exceeds_service"]:
                    return "⚠️ Need human check (transport hours longer than service hours)"
                var = row["Variance"]
                if var > 0.05:
                    return "🚨 Vendor Overbilled"
                elif var < -0.05:
                    return "⚠️ Vendor Underbilled"
                return "✅ Match"

            recon_df["Status"] = recon_df.apply(get_timesheet_status, axis=1)

            display_recon_df = recon_df[[
                "Date",
                "Billed Hours (Invoice)",
                "Service Hours (Timesheet)",
                "Justified Hours",
                "Variance",
                "Status"
            ]]
            styled_recon = display_recon_df.style.map(style_variance, subset=['Variance'])

            st.subheader("Final Invoice Match Result")
            st.write("Comparing total billed hours on the summary against **Justified Hours** (`Service Hours (Timesheet)` minus travel deduction plus transport trips).")
            st.dataframe(styled_recon, use_container_width=True, hide_index=True)
        else:
            st.info("No timesheet hours were found in this document.")
        st.markdown("---")

        # ---------------------------------------------------------
        # SECTION 4: ITEMIZED THIRD-PARTY RECEIPTS
        # ---------------------------------------------------------
        st.header("💊 4. Itemized Third-Party Receipts & Surcharges")
        st.write("Line-by-line cross-check of extracted vendor claims vs. actual calculated receipt evidence.")

        df_tp = df[df['service'].str.contains('PHARMACY|SURCHARGE|REIMBURSEMENT|UBER', case=False, na=False)].copy()

        if tp_data_list or not df_tp.empty:
            if not receipts_df.empty:
                receipts_df = receipts_df.rename(columns={"date": "Date", "vendor": "Receipt Vendor"})
            else:
                receipts_df = pd.DataFrame(columns=["Date", "Receipt Vendor", "Calculated Base", "Calculated Surcharge"])

            is_surcharge = df_tp['service'].str.contains('SURCHARGE', case=False, na=False)
            ext_base = df_tp[~is_surcharge].groupby('date')['subtotal'].sum().reset_index().rename(columns={"date": "Date", "subtotal": "Extracted Base (Summary)"})
            ext_sur = df_tp[is_surcharge].groupby('date')['subtotal'].sum().reset_index().rename(columns={"date": "Date", "subtotal": "Extracted Surcharge (Summary)"})

            tp_recon = receipts_df.merge(ext_base, on="Date", how="outer").merge(ext_sur, on="Date", how="outer").fillna(0)

            tp_recon["Base Match"] = tp_recon.apply(
                lambda r: "✅" if abs(r.get("Extracted Base (Summary)", 0) - r.get("Calculated Base", 0)) <= 0.05 else f"❌ Mismatch (+${(r.get('Extracted Base (Summary)', 0) - r.get('Calculated Base', 0)):.2f})",
                axis=1
            )
            tp_recon["Surcharge Match"] = tp_recon.apply(
                lambda r: "✅" if abs(r.get("Extracted Surcharge (Summary)", 0) - r.get("Calculated Surcharge", 0)) <= 0.05 else f"❌ Mismatch (+${(r.get('Extracted Surcharge (Summary)', 0) - r.get('Calculated Surcharge', 0)):.2f})",
                axis=1
            )

            display_tp = tp_recon[["Date", "Receipt Vendor", "Calculated Base", "Extracted Base (Summary)", "Base Match", "Calculated Surcharge", "Extracted Surcharge (Summary)", "Surcharge Match"]]
            st.dataframe(display_tp, use_container_width=True, hide_index=True)
        else:
            st.info("No third-party reimbursements or surcharges found in this document.")

    else:
        st.error("No service rows were extracted. Please check the PDF quality or prompt.")

elif uploaded_file and not api_key:
    st.warning("Please enter your Gemini API key to begin.")
