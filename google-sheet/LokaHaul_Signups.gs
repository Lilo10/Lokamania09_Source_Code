/**
 * Lokamania 10 · Loka Haul sign-ups → booth
 *
 * Lets mylokamania.com/booth read new sign-ups from this sheet every 2 minutes.
 * Only someone with the secret code below can read it, so phone numbers stay private.
 *
 * SETUP (once):
 *  1. In the Google Sheet with the form responses: Extensions → Apps Script.
 *  2. Delete everything there, paste this whole file, press Save (💾).
 *  3. Deploy → New deployment → ⚙ Select type → Web app.
 *       Execute as: Me      Who has access: Anyone
 *     Press Deploy, allow access when Google asks, and copy the Web app URL (ends in /exec).
 *  4. On Render, add two Environment Variables:
 *       SIGNUP_SHEET_URL     = the Web app URL from step 3
 *       SIGNUP_SHEET_SECRET  = the SECRET below (exactly the same)
 */

const SECRET = '4EP5n-iNSBoyAIGAj6eUnkz2ZRS2OUd-';

function doGet(e) {
  const p = (e && e.parameter) || {};
  if (p.key !== SECRET) return reply_({ ok: false, error: 'Wrong secret code' });

  const book = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = book.getSheets().find(s => /^form responses/i.test(s.getName())) || book.getSheets()[0];
  const values = sheet.getDataRange().getDisplayValues();
  if (values.length < 1) return reply_({ ok: true, rows: [], next: 1 });

  const head = values[0].map(h => String(h).toLowerCase());
  const find = keys => head.findIndex(h => keys.some(k => h.indexOf(k) !== -1));
  const iPhone = find(['phone', 'mobile', 'whatsapp']);
  const iName = find(['full name', 'name']);
  const iMail = find(['email']);
  if (iPhone < 0 || iName < 0) return reply_({ ok: false, error: 'Could not find the Phone and Name columns' });

  const since = Math.max(1, parseInt(p.since, 10) || 1);   // row to start from (row 0 is the header)
  const rows = [];
  for (let r = since; r < values.length; r++) {
    rows.push([values[r][iName], values[r][iPhone], iMail >= 0 ? values[r][iMail] : '']);
  }
  return reply_({ ok: true, rows: rows, next: values.length });
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
