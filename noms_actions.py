"""Nom court de chaque entreprise (pour reconnaître les titres qui parlent d'elle). Liste écrite à la main."""
import json
from pathlib import Path
from actions_collecte import UNIVERS
FIX = {"BAC": "Bank of America", "GS": "Goldman", "MS": "Morgan Stanley", "C": "Citigroup", "WFC": "Wells Fargo",
       "HD": "Home Depot", "JNJ": "Johnson & Johnson", "PG": "Procter", "SPGI": "S&P Global", "MMC": "Marsh",
       "BLK": "BlackRock", "CVS": "CVS", "CI": "Cigna", "ELV": "Elevance", "HCA": "HCA", "T": "AT&T",
       "VZ": "Verizon", "TMUS": "T-Mobile", "GE": "GE", "RTX": "RTX", "UPS": "UPS", "UNP": "Union Pacific",
       "NEE": "NextEra", "SO": "Southern", "APD": "Air Products", "SHW": "Sherwin", "F": "Ford",
       "GM": "General Motors", "CMG": "Chipotle", "ORLY": "O'Reilly", "AZO": "AutoZone", "MCD": "McDonald",
       "LOW": "Lowe", "DIS": "Disney", "BKNG": "Booking", "MAR": "Marriott", "AMD": "AMD", "IBM": "IBM",
       "TXN": "Texas Instruments", "ADI": "Analog Devices", "PANW": "Palo Alto", "COP": "Conoco", "EOG": "EOG",
       "SLB": "SLB", "LMT": "Lockheed", "DE": "Deere", "CAT": "Caterpillar", "BA": "Boeing", "HON": "Honeywell",
       "TMO": "Thermo Fisher", "ABT": "Abbott", "DHR": "Danaher", "BMY": "Bristol", "ISRG": "Intuitive",
       "SYK": "Stryker", "VRTX": "Vertex", "REGN": "Regeneron", "UNH": "UnitedHealth", "META": "Meta",
       "GOOGL": "Alphabet", "AMZN": "Amazon", "SCHW": "Schwab", "AXP": "American Express", "CB": "Chubb",
       "PGR": "Progressive", "COST": "Costco", "PEP": "PepsiCo", "KO": "Coca-Cola", "LLY": "Lilly", "MRK": "Merck",
       "CVX": "Chevron", "XOM": "Exxon", "MA": "Mastercard", "V": "Visa", "JPM": "JPMorgan", "NOW": "ServiceNow",
       "INTU": "Intuit", "AMAT": "Applied Materials", "MU": "Micron", "LRCX": "Lam Research", "CRM": "Salesforce",
       "ADBE": "Adobe", "NFLX": "Netflix", "WMT": "Walmart", "TGT": "Target", "SBUX": "Starbucks", "NKE": "Nike",
       "CMCSA": "Comcast", "DUK": "Duke", "LIN": "Linde", "ABNB": "Airbnb", "MDT": "Medtronic", "GILD": "Gilead",
       "AMGN": "Amgen", "PFE": "Pfizer", "ABBV": "AbbVie", "AVGO": "Broadcom", "TSLA": "Tesla", "NVDA": "Nvidia",
       "MSFT": "Microsoft", "AAPL": "Apple", "INTC": "Intel", "CSCO": "Cisco", "ORCL": "Oracle", "QCOM": "Qualcomm",
       "UBER": "Uber", "SHOP": "Shopify", "PYPL": "PayPal"}
missing = [s for s in UNIVERS if s not in FIX]
print("sans nom :", missing)
Path("data/actions/_noms.json").write_text(json.dumps({s: FIX.get(s, s) for s in UNIVERS}, ensure_ascii=False), encoding="utf-8")
