//! The show-graph screen: print the weight-over-time bar chart into the history
//! area and return to the weight menu.
//!
//! Choosing "show graph" first asks how far back to look — a field prefilled
//! with the whole terminal row's worth of days (or just the days the data
//! spans, whichever is smaller), Enter accepting the default and a different
//! number typed in place, like the log-weight date field. Then it
//! prints a framed section titled `Weight over last N days (kg) - 7 day
//! average` where every column is one day, drawn one of two ways. A day with a
//! recorded weigh-in draws a **bar** of that day's **trailing 7-day moving
//! average**: the mean of its daily means over the day and the six days before
//! it (a day weighed several times counts once, through its own mean). A day
//! with no weigh-in draws a full-height red shade block (`░`, the ASCII-176
//! light shade), so a forgot-to-weigh day stays visibly marked instead of
//! vanishing (on a window with nothing between them, such markers are what the
//! row shows). For the averages, a missing day
//! that sits *between* two recorded ones is filled with the linear
//! interpolation of their daily means, so it still carries its expected value
//! into the windows after it; a missing stretch at either end of the data
//! (before the first weigh-in or after the last) has no second neighbour to
//! interpolate against, and stays contributing nothing to any average — a run
//! of un-logged recent days is flagged but never lets an imputed value move
//! the trend. The drawing itself —
//! eighth-precise bar rows, the labelled scale, the cornered axis line with
//! its `┬` markers under the caption's two dates, and the width bucketing —
//! lives in the shared renderer [`super::graph::graph_lines`], reusable for
//! any other graph-able series; this screen only prepares the weight data
//! (the per-day columns), the span question, and the title and
//! caption. Escaping the span question prints nothing but returns to the
//! weight menu, and an empty window gets a one-line note instead of an empty
//! chart ([`super::weight_menu`]).

use std::collections::HashMap;

use chrono::{Days, Local, NaiveDate};
use rusqlite::Connection;

use crate::domain::WeightMeasurement;

use crate::ui::utils::{ReadOutcome, Shell, UiError};

use super::Menu;
use super::graph::Column;
use super::graph::graph_lines;
use super::item_options::round2;
use super::select_session::format_date;

/// How many columns the y-axis side (a weight label plus ` ┤`) takes on each
/// row, so the default span measures the room left for one-column-per-day bars.
const Y_AXIS_GUTTER: u16 = 7;

/// The longest span accepted, so an absurd number can't walk the whole window
/// through its per-day loops (ten years is more history than any trend needs).
const MAX_DAYS: u32 = 3660;

/// Ask the user how many days the graph looks back at, print it, and return to
/// the weight menu. A store with no weigh-ins at all says so before asking;
/// a window with none in it gets a note rather than an empty chart.
pub(super) fn run(shell: &mut Shell, conn: &Connection) -> Result<Option<Menu>, UiError> {
    let measurements = WeightMeasurement::all(conn)?;
    if measurements.is_empty() {
        shell.log("No weigh-ins yet — log one first");
        return Ok(Some(Menu::Weight));
    }
    let today = Local::now().date_naive();
    let width = shell.width();
    // The span is prefilled to hug the data and the row — as many one-day
    // columns as fit the terminal width, capped by how far back the weigh-ins
    // actually go — and stays editable for a custom window.
    let Some(days) = ask_days(shell, suggested_days(&measurements, today, width))? else {
        return Ok(Some(Menu::Weight)); // Escape: nothing printed
    };
    // `width` was queried just above, so it still reflects the live row the
    // plot renders into; the shared renderer buckets a custom span that would
    // exceed it. The renderer draws whatever series — this is the weight one.
    let (first, values) = daily_trend(&measurements, today, days);
    let lines = graph_lines(
        &format!("Weight over last {days} days (kg) - 7 day average"),
        &values,
        &format_date(first),
        &format_date(today),
        |bound| format!("{}", round2(bound)),
        width,
    );
    if lines.is_empty() {
        shell.log(format!("No weigh-ins in the last {days} days."));
    } else {
        shell.log_section(lines);
    }
    Ok(Some(Menu::Weight))
}

/// The size the "Graph span (days)" field defaults to: the terminal width's
/// worth of one-column-per-day bars (width minus the y-axis gutter), capped by
/// how many days the stored weigh-ins actually span — from the first through
/// today — whichever is smaller. A long history thus fills the whole row, and
/// a short one doesn't show a wide empty window. Always at least 1 and at most
/// [`MAX_DAYS`].
fn suggested_days(measurements: &[WeightMeasurement], today: NaiveDate, width: u16) -> u32 {
    let fit = u32::from(width.saturating_sub(Y_AXIS_GUTTER)).max(1);
    let earliest = measurements.iter().map(|m| m.date).min().unwrap_or(today);
    let data_days = (today - earliest).num_days().max(0) as u32 + 1;
    fit.min(data_days).min(MAX_DAYS)
}

/// Ask how many days the graph should span — prefilled with `default_days`
/// ([`suggested_days`]'s answer), editable like any defaulted field, re-asking
/// with what was typed when it won't parse as a span. `None` when the user
/// cancels with Escape.
fn ask_days(shell: &mut Shell, default_days: u32) -> Result<Option<u32>, UiError> {
    let mut pending = default_days.to_string();
    loop {
        let outcome = shell.read_line(Some("Graph span (days)".to_string()), None, &pending)?;
        match outcome {
            ReadOutcome::Value(raw) => {
                let days = raw
                    .trim()
                    .parse::<u32>()
                    .ok()
                    .filter(|days| (1..=MAX_DAYS).contains(days));
                match days {
                    Some(days) => return Ok(Some(days)),
                    None => {
                        shell.log(format!("Enter a number of days between 1 and {MAX_DAYS}"));
                        pending = raw;
                    }
                }
            }
            ReadOutcome::Cancelled { .. } => return Ok(None),
        }
    }
}

/// The graph's per-day columns ending at `today` (oldest first). A day with a
/// recorded weigh-in becomes a [`Column::Bar`] carrying the mean of its
/// *trailing* 7-day window of daily means — the day itself and the six before
/// it, a day weighed several times counting once through its own mean. A day
/// with no weigh-in becomes a [`Column::Missing`] (drawn as a full-height
/// marker), and feeds the averages as follows: a gap lying *between* two
/// recorded days is filled with the linear interpolation of their daily means,
/// so a skipped day still carries its expected value into the windows after
/// it; a missing stretch at either end of the data (before the first recorded
/// day or after the last) has no second neighbour to interpolate against, so
/// it stays `Missing` and contributes nothing to any average. Returns the
/// window's first (oldest column's) date alongside, for the axis caption.
fn daily_trend(
    measurements: &[WeightMeasurement],
    today: NaiveDate,
    days: u32,
) -> (NaiveDate, Vec<Column>) {
    // One mean per day over that day's weigh-ins — the unit the 7-day window
    // averages, so a day weighed several times counts once instead of skewing
    // the trend toward whoever steps on the scale often.
    let mut daily: HashMap<NaiveDate, (f64, u32)> = HashMap::new();
    for measurement in measurements {
        let slot = daily.entry(measurement.date).or_insert((0.0, 0));
        slot.0 += measurement.weight_kg;
        slot.1 += 1;
    }
    let first = today
        .checked_sub_days(Days::new(u64::from(days - 1)))
        .unwrap();
    // The earliest date any column's trailing-7 window reaches back to, six
    // days before the first column: the trend's values ride on it, so a
    // weigh-in just outside the chosen span still steers the first columns the
    // way a moving average should.
    let window_start = first.checked_sub_days(Days::new(6)).unwrap();
    // The effective daily-mean series over that whole reach, a missing day as
    // `None`. It is what the 7-day windows average, with interior gaps filled
    // below so a skipped day still counts (at its interpolated weight) in the
    // days after it; a `None` left in place at the run's ends says "no data",
    // which neither fakes a value nor pulls a window down.
    let mut effective: Vec<Option<f64>> = Vec::new();
    for i in 0..=(today - window_start).num_days() {
        let day = window_start.checked_add_days(Days::new(i as u64)).unwrap();
        effective.push(daily.get(&day).map(|(sum, n)| sum / f64::from(*n)));
    }
    // Interpolate each stretch of missing days lying between two recorded
    // ones, so those days contribute their expected value to later windows.
    let mut prev: Option<(usize, f64)> = None;
    for i in 0..effective.len() {
        let Some(value) = effective[i] else { continue };
        if let Some((p, start_value)) = prev
            && i > p + 1
        {
            let span = i - p;
            for (offset, slot) in effective[p + 1..i].iter_mut().enumerate() {
                let fraction = (offset + 1) as f64 / span as f64;
                *slot = Some(start_value + (value - start_value) * fraction);
            }
        }
        prev = Some((i, value));
    }
    // One column per span day: a recorded day's bar is its trailing-7 mean of
    // the effective series; a day nobody stood on is a missing marker.
    let mut columns = Vec::with_capacity(days as usize);
    for k in 0..days as usize {
        let day = first.checked_add_days(Days::new(k as u64)).unwrap();
        if !daily.contains_key(&day) {
            columns.push(Column::Missing);
            continue;
        }
        let mut sum = 0.0;
        let mut count = 0u32;
        for &value in &effective[k..k + 7] {
            if let Some(value) = value {
                sum += value;
                count += 1;
            }
        }
        columns.push(Column::Bar(sum / f64::from(count)));
    }
    (first, columns)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn date(y: i32, mo: u32, d: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(y, mo, d).unwrap()
    }

    /// A measurement on `date` — only `date` and `weight_kg` matter to the
    /// graph; the rest are placeholders.
    fn measurement(date: NaiveDate, weight_kg: f64) -> WeightMeasurement {
        WeightMeasurement {
            id: 1,
            date,
            created_at: chrono::Utc::now(),
            weight_kg,
        }
    }

    /// The value a bar column carries, panicking if the column is instead the
    /// missing marker.
    fn bar_value(column: &Column) -> f64 {
        match *column {
            Column::Bar(value) => value,
            Column::Missing => panic!("expected a bar column, got a missing marker"),
        }
    }

    /// Asserts `got` and `want` agree to float tolerance, naming their values.
    fn expect(got: f64, want: f64) {
        assert!(
            (got - want).abs() < 1e-9,
            "column value {got} != expected {want}"
        );
    }

    #[test]
    fn daily_trend_interpolates_a_middle_gap_into_the_averages() {
        // Weigh-ins on 08, 09, 10 and 12 (11 skipped), a 5-day window ending
        // at 12: day 11 has no weigh-in, so it draws the missing marker, but
        // its value (interpolated between 10's 86 and 12's 88 -> 87) still
        // feeds the trailing-7 averages of the days after it.
        let measurements = [
            measurement(date(2026, 1, 8), 84.0),
            measurement(date(2026, 1, 9), 85.0),
            measurement(date(2026, 1, 10), 86.0),
            measurement(date(2026, 1, 12), 88.0),
        ];
        let (first, columns) = daily_trend(&measurements, date(2026, 1, 12), 5);
        assert_eq!(first, date(2026, 1, 8));
        assert_eq!(
            columns
                .iter()
                .map(|c| matches!(c, Column::Missing))
                .collect::<Vec<_>>(),
            [false, false, false, true, false]
        );
        expect(bar_value(&columns[0]), 84.0); // (84) — only its own day
        expect(bar_value(&columns[1]), 84.5); // (84 + 85) / 2
        expect(bar_value(&columns[2]), 85.0); // (84 + 85 + 86) / 3
        expect(bar_value(&columns[4]), 86.0); // (84 + 85 + 86 + 87 + 88) / 5
    }

    #[test]
    fn daily_trend_counts_a_multiple_weigh_in_day_once_through_its_mean() {
        // Two weigh-ins on 08 (84 and 86 -> mean 85), one on 09 (87): the named
        // days' values are those days' means, and 09's trailing window holds
        // both days' means, not all three readings.
        let measurements = [
            measurement(date(2026, 1, 8), 84.0),
            measurement(date(2026, 1, 8), 86.0),
            measurement(date(2026, 1, 9), 87.0),
        ];
        let (_, columns) = daily_trend(&measurements, date(2026, 1, 9), 2);
        assert_eq!(columns.len(), 2);
        assert!(
            columns.iter().all(|c| matches!(c, Column::Bar(_))),
            "both days were weighed in: no missing markers expected"
        );
        expect(bar_value(&columns[0]), 85.0);
        expect(bar_value(&columns[1]), 86.0); // (85 + 87) / 2
    }

    #[test]
    fn daily_trend_reads_a_window_with_no_data_as_all_missing() {
        // Two weigh-ins, both far outside the window under test.
        let measurements = [
            measurement(date(2020, 6, 15), 83.25),
            measurement(date(2026, 1, 1), 82.0),
        ];
        let (_, columns) = daily_trend(&measurements, date(2026, 3, 1), 10);
        assert!(
            columns.iter().all(|c| matches!(c, Column::Missing)),
            "a window with no weigh-ins flags every column as missing"
        );
    }

    #[test]
    fn daily_trend_marks_trailing_gaps_without_interpolating_them() {
        // Weigh-ins on 01 and 05 of a 7-day window ending at 07: days 02-04
        // sit between two recorded days and are interpolated into the
        // averages, but days 06 and 07 (after the last weigh-in) have nothing
        // after them to interpolate against — they draw the missing marker and
        // their absence never moves a bar (05's is the mean of exactly its
        // five recorded window days, 82.0, not of any imputed 06/07 value).
        let measurements = [
            measurement(date(2026, 1, 1), 80.0),
            measurement(date(2026, 1, 5), 84.0),
        ];
        let (_, columns) = daily_trend(&measurements, date(2026, 1, 7), 7);
        assert_eq!(
            columns
                .iter()
                .map(|c| matches!(c, Column::Missing))
                .collect::<Vec<_>>(),
            [false, true, true, true, false, true, true]
        );
        expect(bar_value(&columns[0]), 80.0); // (80) — only its own day
        expect(bar_value(&columns[4]), 82.0); // (80 + 81 + 82 + 83 + 84) / 5
    }

    #[test]
    fn daily_trend_marks_leading_gaps_without_interpolating_them() {
        // A 5-day window ending at 06 whose data starts at 03: days 01-02 lie
        // before the first weigh-in, so they draw the missing marker and never
        // borrow a value from the data — the first bar is exactly its own day.
        // Day 05, lying between recorded 04 and 06, is interpolated into 06's
        // trailing mean even though its own column is flagged missing.
        let measurements = [
            measurement(date(2026, 1, 3), 82.0),
            measurement(date(2026, 1, 4), 85.0),
            measurement(date(2026, 1, 6), 88.0),
        ];
        let (_, columns) = daily_trend(&measurements, date(2026, 1, 6), 5);
        assert_eq!(
            columns
                .iter()
                .map(|c| matches!(c, Column::Missing))
                .collect::<Vec<_>>(),
            [true, false, false, true, false]
        );
        expect(bar_value(&columns[1]), 82.0); // day 03 — only its own day
        expect(bar_value(&columns[2]), 83.5); // day 04 — (82 + 85) / 2
        // day 06 — (82 + 85 + day 05's interpolated 86.5 + 88) / 4
        expect(bar_value(&columns[4]), 85.375);
    }

    #[test]
    fn suggested_days_fills_the_row_when_the_data_is_long() {
        // A weigh-in months ago and one today: more days of data than fit the
        // row (60 − 7), so the default is a column per day across the whole row.
        let measurements = [
            measurement(date(2026, 1, 1), 82.0),
            measurement(date(2026, 11, 4), 82.0),
        ];
        assert_eq!(suggested_days(&measurements, date(2026, 11, 4), 60), 53);
    }

    #[test]
    fn suggested_days_is_capped_by_the_data_span_when_short() {
        // Two weigh-ins three days apart: the default hugs the data (3 days),
        // not the whole row.
        let measurements = [
            measurement(date(2026, 11, 1), 82.0),
            measurement(date(2026, 11, 3), 82.0),
        ];
        assert_eq!(suggested_days(&measurements, date(2026, 11, 3), 60), 3);
    }

    #[test]
    fn suggested_days_stays_sane_on_extreme_widths_and_dates() {
        // A single weigh-in today: there's one day of data, whatever the width.
        let today = [measurement(date(2026, 11, 4), 82.0)];
        assert_eq!(suggested_days(&today, date(2026, 11, 4), u16::MAX), 1);
        // A very old backdate on a huge terminal: the span still can't exceed
        // MAX_DAYS (ten years), even though the raw data goes back decades.
        let old = [measurement(date(1990, 1, 1), 82.0)];
        assert_eq!(suggested_days(&old, date(2026, 11, 4), u16::MAX), MAX_DAYS);
    }
}
