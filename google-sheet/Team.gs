/**
 * Lokamania · Join-the-team applications -> Google Sheet
 *
 * mylokamania.com/team sends every application here. One tab, "Team", one row per application.
 * The team can type in three columns: "Status" (dropdown), "Assigned role" (dropdown) and
 * "Team notes". Those three are never overwritten by the website. Everything else is mirrored
 * from the website's database. "Under 18?" turns orange so you can ask for parent consent.
 *
 * SETUP (once, in a NEW Google Sheet made for the team):
 *  1. Extensions -> Apps Script. Delete everything there, paste this whole file.
 *  2. Change SECRET below to a long random code (30+ characters), then press Save.
 *  3. Deploy -> New deployment -> gear icon -> Web app.
 *       Execute as: Me        Who has access: Anyone
 *     Press Deploy, allow access when Google asks, copy the Web app URL (ends in /exec).
 *  4. On Render (Environment tab), add two variables:
 *       TEAM_SHEET_URL     = the Web app URL from step 3
 *       TEAM_SHEET_SECRET  = the same code you put in SECRET
 *
 * After you change this script later: Deploy -> Manage deployments -> Edit -> New version.
 */

const SECRET = 'PASTE-THE-SECRET-CODE-HERE';
const TAB = 'Team';
const STATUSES = ['New', 'Shortlisted', 'Interview', 'Accepted', 'Waitlist', 'Not this time'];
const ROLES = ['Operations volunteer', 'Zone leader', 'Production', 'Brand relations', 'Sales', 'Photographer',
  'Videographer', 'Content creator', 'Social media', 'Design', 'Sponsorships', 'Shopper experience'];
const KEEP = ['Status', 'Assigned role', 'Team notes'];   // columns the team owns
const BLUE = '#0d00f1', CREAM = '#f7f0e3', ORANGE = '#ffd9c7';

function doGet() { return reply_({ ok: true, alive: true }); }

function doPost(e) {
  let body;
  try { body = JSON.parse(e.postData.contents); } catch (err) { return reply_({ ok: false, error: 'bad request' }); }
  if (!body || body.secret !== SECRET) return reply_({ ok: false, error: 'unauthorized' });
  if (body.action !== 'upsert') return reply_({ ok: false, error: 'unknown action' });
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const headers = body.headers || [];
    const sheet = ensureTab_(ss, headers);
    const result = upsert_(sheet, headers, body.rows || []);
    SpreadsheetApp.flush();
    return reply_(Object.assign({ ok: true }, result));
  } catch (err) {
    return reply_({ ok: false, error: String(err && err.message ? err.message : err) });
  } finally { lock.releaseLock(); }
}

function dropdown_(sheet, headers, name, list) {
  const col = headers.indexOf(name) + 1;
  if (col > 0) {
    sheet.getRange(2, col, Math.max(sheet.getMaxRows() - 1, 1), 1).setDataValidation(
      SpreadsheetApp.newDataValidation().requireValueInList(list, true).setAllowInvalid(true).build());
  }
}

function ensureTab_(ss, headers) {
  let sheet = ss.getSheetByName(TAB);
  if (!sheet) {
    sheet = ss.insertSheet(TAB, 0);
    const first = ss.getSheets().find(s => /^(Sheet1|Sheet 1)$/.test(s.getName()));
    if (first && first.getLastRow() === 0 && ss.getSheets().length > 1) ss.deleteSheet(first);
  }
  if (sheet.getMaxColumns() < headers.length) sheet.insertColumnsAfter(sheet.getMaxColumns(), headers.length - sheet.getMaxColumns());
  const head = sheet.getRange(1, 1, 1, headers.length);
  head.setValues([headers]).setBackground(BLUE).setFontColor(CREAM).setFontWeight('bold').setWrap(true).setVerticalAlignment('middle');
  sheet.setFrozenRows(1);
  sheet.setFrozenColumns(1);
  sheet.setRowHeight(1, 44);
  dropdown_(sheet, headers, 'Status', STATUSES);
  dropdown_(sheet, headers, 'Assigned role', ROLES);
  const ph = headers.indexOf('Phone / WhatsApp') + 1;   // keep a leading 0 or +
  if (ph > 0) sheet.getRange(2, ph, Math.max(sheet.getMaxRows() - 1, 1), 1).setNumberFormat('@');
  const u18 = headers.indexOf('Under 18?') + 1;          // orange when "Yes"
  if (u18 > 0) {
    const rule = SpreadsheetApp.newConditionalFormatRule().whenTextEqualTo('Yes').setBackground(ORANGE)
      .setRanges([sheet.getRange(2, u18, Math.max(sheet.getMaxRows() - 1, 1), 1)]).build();
    sheet.setConditionalFormatRules([rule]);
  }
  return sheet;
}

function upsert_(sheet, headers, rows) {
  const width = headers.length;
  const keepIdx = KEEP.map(h => headers.indexOf(h)).filter(i => i >= 0);
  const index = {};
  const last = sheet.getLastRow();
  if (last > 1) sheet.getRange(2, 1, last - 1, 1).getValues().forEach((r, i) => { if (r[0] !== '') index[String(r[0])] = i + 2; });
  let added = 0, updated = 0;
  rows.forEach(row => {
    const padded = row.slice(0, width);
    while (padded.length < width) padded.push('');
    const key = String(padded[0]);
    if (index[key]) {
      const existing = sheet.getRange(index[key], 1, 1, width).getValues()[0];
      keepIdx.forEach(i => { padded[i] = existing[i]; });
      sheet.getRange(index[key], 1, 1, width).setValues([padded]);
      updated++;
    } else {
      const r = Math.max(sheet.getLastRow(), 1) + 1;
      sheet.getRange(r, 1, 1, width).setValues([padded]);
      index[key] = r;
      added++;
    }
  });
  return { added: added, updated: updated };
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
