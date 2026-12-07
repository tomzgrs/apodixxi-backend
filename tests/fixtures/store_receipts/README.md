# Anonymized store receipt fixtures

These fixtures keep the issuer VATs needed to exercise the app's supported-store
mapping, while using synthetic receipt numbers, dates, products, amounts, and
addresses. The files preserve the provider structures relevant to extraction;
they are not complete customer receipts.

- `mydata_sklavenitis.xml`: myDATA issuer node and summary layout.
- `peppol_bazaar.xml`: UBL supplier tax-scheme layout.
- `entersoft_kritikos.html`: Entersoft issuer header and VAT text layout.
- `webview_market_in.txt`: Epsilon WebView text layout.
- `ambiguous_vats.json`: two mapped VAT candidates, deliberately without a
  trustworthy issuer selection.
