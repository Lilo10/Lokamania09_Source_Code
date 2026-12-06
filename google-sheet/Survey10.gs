/**
 * Lokamania 10 · Brand feedback survey -> Google Sheet
 *
 * mylokamania.com/survey sends every answer here. This script keeps two tabs:
 *   Responses   one row per answer (a repeat from the same brand is marked "Repeat of #N")
 *   Summary     live counts and averages, calculated with formulas from Responses
 *
 * SETUP (once, in a NEW Google Sheet made for the survey):
 *  1. Extensions -> Apps Script. Delete everything there, paste this whole file.
 *  2. Change SECRET below to the secret code you were given, then press Save.
 *  3. Deploy -> New deployment -> gear icon -> Web app.
 *       Execute as: Me        Who has access: Anyone
 *     Press Deploy, allow access when Google asks, and copy the Web app URL (ends in /exec).
 *  4. On Railway, add two variables:
 *       SURVEY_SHEET_URL     = the Web app URL from step 3
 *       SURVEY_SHEET_SECRET  = the same secret code you put in SECRET
 *
 * After you change this script later: Deploy -> Manage deployments -> Edit -> New version
 * (the link stays the same).
 */

const SECRET = 'PASTE-THE-SECRET-CODE-HERE';

const RESPONSES_TAB = 'Responses';
const SUMMARY_TAB = 'Summary';
const RED = '#9f3230';
const CREAM = '#f6ecd6';

function doGet() {
  return reply_({ ok: true, alive: true });
}

function doPost(e) {
  let body;
  try {
    body = JSON.parse(e.postData.contents);
  } catch (err) {
    return reply_({ ok: false, error: 'bad request' });
  }
  if (!body || body.secret !== SECRET) return reply_({ ok: false, error: 'unauthorized' });
  if (body.action !== 'upsert') return reply_({ ok: false, error: 'unknown action' });

  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const headers = body.headers || [];
    const sheet = ensureResponses_(ss, headers);
    const result = upsert_(sheet, headers, body.rows || []);
    buildSummary_(ss, sheet, headers, body.summary || {});
    SpreadsheetApp.flush();
    return reply_(Object.assign({ ok: true }, result));
  } catch (err) {
    return reply_({ ok: false, error: String(err && err.message ? err.message : err) });
  } finally {
    lock.releaseLock();
  }
}

/** Create the Responses tab, or repair its header row if the questions changed. */
function ensureResponses_(ss, headers) {
  let sheet = ss.getSheetByName(RESPONSES_TAB);
  if (!sheet) {
    sheet = ss.insertSheet(RESPONSES_TAB, 0);
    // Remove the empty default tab if it is still there.
    const first = ss.getSheets().find(s => /^(Sheet1|Sheet 1)$/.test(s.getName()));
    if (first && first.getLastRow() === 0 && ss.getSheets().length > 2) ss.deleteSheet(first);
  }
  if (sheet.getMaxColumns() < headers.length) {
    sheet.insertColumnsAfter(sheet.getMaxColumns(), headers.length - sheet.getMaxColumns());
  }
  const current = sheet.getRange(1, 1, 1, headers.length).getValues()[0];
  const same = headers.every((h, i) => String(current[i]) === String(h));
  if (!same) {
    sheet.getRange(1, 1, 1, headers.length).setValues([headers]);
  }
  const head = sheet.getRange(1, 1, 1, headers.length);
  head.setBackground(RED).setFontColor(CREAM).setFontWeight('bold').setWrap(true).setVerticalAlignment('middle');
  sheet.setFrozenRows(1);
  sheet.setFrozenColumns(4); // #, Submitted, Repeat?, Brand name
  sheet.setRowHeight(1, 60);
  // Keep WhatsApp numbers as text so a leading 0 is not dropped.
  const wa = headers.indexOf('WhatsApp');
  if (wa >= 0) sheet.getRange(2, wa + 1, Math.max(sheet.getMaxRows() - 1, 1), 1).setNumberFormat('@');
  return sheet;
}

/** Update the row whose "#" (column A) matches, or add it at the bottom. */
function upsert_(sheet, headers, rows) {
  const width = headers.length;
  const last = sheet.getLastRow();
  const index = {};
  if (last > 1) {
    sheet.getRange(2, 1, last - 1, 1).getValues().forEach((r, i) => {
      if (r[0] !== '') index[String(r[0])] = i + 2;
    });
  }
  let added = 0, updated = 0;
  rows.forEach(row => {
    const padded = row.slice(0, width);
    while (padded.length < width) padded.push('');
    const key = String(padded[0]);
    if (index[key]) {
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

function colLetter_(n) {
  let s = '';
  while (n > 0) {
    const m = (n - 1) % 26;
    s = String.fromCharCode(65 + m) + s;
    n = Math.floor((n - m) / 26);
  }
  return s;
}

/** Rebuild the Summary tab: every number is a formula over the Responses tab. */
function buildSummary_(ss, responses, headers, spec) {
  let sheet = ss.getSheetByName(SUMMARY_TAB);
  if (!sheet) sheet = ss.insertSheet(SUMMARY_TAB, 1);
  sheet.clear();
  const col = h => {
    const i = headers.indexOf(h);
    return i < 0 ? null : "Responses!$" + colLetter_(i + 1) + "$2:$" + colLetter_(i + 1);
  };
  const rows = [];
  const bold = [];
  const put = (a, b, c) => rows.push([a, b === undefined ? '' : b, c === undefined ? '' : c]);

  put('Lokamania 10 · Brand feedback survey', '', '');
  bold.push(1);
  put('Updated', new Date(), '');
  put('', '', '');
  const seq = col('#'), rep = col('Repeat?');
  put('Answers received', '=COUNTA(' + seq + ')', '');
  put('Of which repeats from the same brand', '=COUNTIF(' + rep + ',"Repeat*")', '');
  put('Unique brands (first answers)', '=B4-B5', '');
  put('Counts below include every answer; repeats are listed in Responses.', '', '');
  put('', '', '');

  if (spec.totalSales && col(spec.totalSales)) {
    put('Total sales reported (EGP)', '=SUM(' + col(spec.totalSales) + ')', '');
    put('Brands that reported sales', '=COUNT(' + col(spec.totalSales) + ')', '');
    put('', '', '');
  }

  put('Average rating (1 = poor, 5 = excellent)', 'Average', 'Answers');
  bold.push(rows.length);
  (spec.ratings || []).forEach(h => {
    const c = col(h);
    if (!c) return;
    put(h.replace(/^Rating: /, ''), '=IFERROR(ROUND(AVERAGE(' + c + '),2),"")', '=COUNT(' + c + ')');
  });
  put('', '', '');

  (spec.choices || []).forEach(q => {
    const c = col(q.header);
    if (!c) return;
    put(q.header, 'Answers', 'Share');
    bold.push(rows.length);
    const first = rows.length + 1, lastRow = first + q.options.length - 1;
    q.options.forEach(opt => {
      const r = rows.length + 1;
      put(opt, '=COUNTIF(' + c + ',"' + String(opt).replace(/"/g, '""') + '")',
          '=IFERROR(B' + r + '/SUM(B$' + first + ':B$' + lastRow + '),0)');
    });
    put('', '', '');
  });

  sheet.getRange(1, 1, rows.length, 3).setValues(rows.map(r => r.map(v => (typeof v === 'string' && v.charAt(0) === '=') ? '' : v)));
  // Formulas must be set separately.
  rows.forEach((r, i) => {
    [1, 2].forEach(j => {
      if (typeof r[j] === 'string' && r[j].charAt(0) === '=') sheet.getRange(i + 1, j + 1).setFormula(r[j]);
    });
  });
  bold.forEach(r => sheet.getRange(r, 1, 1, 3).setFontWeight('bold').setBackground(CREAM));
  sheet.getRange(1, 1).setFontSize(14).setFontColor(RED);
  sheet.getRange(2, 2).setNumberFormat('yyyy-mm-dd hh:mm');
  // Percent format for the Share column of choice blocks.
  rows.forEach((r, i) => {
    if (typeof r[2] === 'string' && r[2].indexOf('IFERROR(B') >= 0) sheet.getRange(i + 1, 3).setNumberFormat('0%');
  });
  sheet.setColumnWidth(1, 380);
  sheet.setColumnWidth(2, 110);
  sheet.setColumnWidth(3, 90);
  sheet.setFrozenRows(1);
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
