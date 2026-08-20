//! A GitHub-style token-activity heatmap for locally served models.
//!
//! fx's own usage ledger reconciles against Vercel's generation/billing API, so
//! against a local bridge every turn lands in ~/.fx/usage.jsonl as an incident
//! with `completeness: incomplete` and no token counts. The bridge, which sees
//! every request, writes the real counts to ~/.fx/local-usage.jsonl instead.
//! This renders that file.
//!
//! Nothing here is estimated: a day with no recorded turn is drawn empty, and
//! the grid simply starts sparse until enough days have been logged.

const std = @import("std");

const io_mod = @import("../core/shared/io.zig");

const Allocator = std.mem.Allocator;

const ms_per_day: i64 = 86_400_000;
const weeks = 53;
const max_log_bytes: usize = 32 * 1024 * 1024;

/// Epoch day 0 (1970-01-01) was a Thursday; 0 = Sunday in this grid.
fn weekdayOf(day: i64) u3 {
    return @intCast(@mod(day + 4, 7));
}

const Day = struct {
    tokens: u64 = 0,
    turns: u32 = 0,
};

const max_models = 8;

pub const ModelTotal = struct {
    name: []u8,
    tokens: u64 = 0,
    turns: u64 = 0,
};

pub const Stats = struct {
    lifetime: u64 = 0,
    input: u64 = 0,
    output: u64 = 0,
    peak_day: u64 = 0,
    streak: u32 = 0,
    best_streak: u32 = 0,
    longest_turn_ms: u64 = 0,
    turns: u64 = 0,
    active_days: u32 = 0,
    first_day: ?i64 = null,
};

pub const Data = struct {
    days: []Day,
    first_day: i64,
    stats: Stats,
    models: [max_models]ModelTotal = undefined,
    model_count: usize = 0,

    pub fn deinit(self: *Data, alloc: Allocator) void {
        alloc.free(self.days);
        for (self.models[0..self.model_count]) |model| alloc.free(model.name);
        self.* = undefined;
    }
};

fn u64Field(obj: std.json.ObjectMap, name: []const u8) u64 {
    const value = obj.get(name) orelse return 0;
    return switch (value) {
        .integer => |n| if (n > 0) @intCast(n) else 0,
        .float => |f| if (f > 0) @intFromFloat(f) else 0,
        else => 0,
    };
}

/// Reads the bridge's usage log and buckets it into the visible window.
pub fn collect(alloc: Allocator, home: []const u8, now_ms: i64) !Data {
    const today = @divFloor(now_ms, ms_per_day);
    const last_col_start = today - weekdayOf(today);
    const first_day = last_col_start - (weeks - 1) * 7;

    const days = try alloc.alloc(Day, weeks * 7);
    errdefer alloc.free(days);
    @memset(days, .{});

    var stats: Stats = .{};
    var models: [max_models]ModelTotal = undefined;
    var model_count: usize = 0;
    errdefer for (models[0..model_count]) |model| alloc.free(model.name);

    const path = try std.fs.path.join(alloc, &.{ home, ".fx", "local-usage.jsonl" });
    defer alloc.free(path);

    const bytes = readLog(alloc, path) catch |err| switch (err) {
        error.OutOfMemory => return error.OutOfMemory,
        // No log yet is a normal state, not a failure: render an empty grid.
        else => return .{ .days = days, .first_day = first_day, .stats = stats },
    };
    defer alloc.free(bytes);

    var lines = std.mem.splitScalar(u8, bytes, '\n');
    while (lines.next()) |raw| {
        const line = std.mem.trim(u8, raw, " \t\r");
        if (line.len == 0) continue;

        var parsed = std.json.parseFromSlice(std.json.Value, alloc, line, .{}) catch continue;
        defer parsed.deinit();
        if (parsed.value != .object) continue;
        const obj = parsed.value.object;

        const ts_value = obj.get("ts_ms") orelse continue;
        const ts: i64 = switch (ts_value) {
            .integer => |n| n,
            else => continue,
        };

        const tokens = u64Field(obj, "input") + u64Field(obj, "output");
        stats.lifetime += tokens;
        stats.input += u64Field(obj, "input");
        stats.output += u64Field(obj, "output");
        stats.turns += 1;

        const turn_ms = u64Field(obj, "ms");
        if (turn_ms > stats.longest_turn_ms) stats.longest_turn_ms = turn_ms;

        if (obj.get("model")) |model_value| {
            if (model_value == .string) {
                const name = model_value.string;
                var found = false;
                for (models[0..model_count]) |*model| {
                    if (std.mem.eql(u8, model.name, name)) {
                        model.tokens += tokens;
                        model.turns += 1;
                        found = true;
                        break;
                    }
                }
                if (!found and model_count < max_models) {
                    models[model_count] = .{
                        .name = try alloc.dupe(u8, name),
                        .tokens = tokens,
                        .turns = 1,
                    };
                    model_count += 1;
                }
            }
        }

        const day = @divFloor(ts, ms_per_day);
        if (stats.first_day == null or day < stats.first_day.?) stats.first_day = day;

        if (day < first_day or day > today) continue;
        const index: usize = @intCast(day - first_day);
        if (index >= days.len) continue;
        days[index].tokens += tokens;
        days[index].turns += 1;
    }

    for (days) |day| {
        if (day.turns == 0) continue;
        stats.active_days += 1;
        if (day.tokens > stats.peak_day) stats.peak_day = day.tokens;
    }

    computeStreaks(days, first_day, today, &stats);
    return .{
        .days = days,
        .first_day = first_day,
        .stats = stats,
        .models = models,
        .model_count = model_count,
    };
}

fn readLog(alloc: Allocator, path: []const u8) ![]u8 {
    const dir_path = std.fs.path.dirname(path) orelse return error.FileNotFound;
    const name = std.fs.path.basename(path);
    var dir = try io_mod.openDirAbsoluteNoFollow(dir_path, .{});
    defer dir.close(io_mod.getIo());
    var file = try io_mod.openExistingRegularFile(dir, name, .read_only);
    defer file.close(io_mod.getIo());
    return io_mod.readFileToEnd(alloc, &file, max_log_bytes);
}

/// Current streak counts back from today, tolerating a still-idle today.
fn computeStreaks(days: []const Day, first_day: i64, today: i64, stats: *Stats) void {
    var run: u32 = 0;
    for (days) |day| {
        if (day.turns > 0) {
            run += 1;
            if (run > stats.best_streak) stats.best_streak = run;
        } else run = 0;
    }

    const today_index_signed = today - first_day;
    if (today_index_signed < 0) return;
    var index: usize = @intCast(@min(today_index_signed, @as(i64, @intCast(days.len - 1))));

    if (days[index].turns == 0) {
        if (index == 0) return;
        index -= 1;
    }
    while (days[index].turns > 0) {
        stats.streak += 1;
        if (index == 0) break;
        index -= 1;
    }
}

// --- rendering -------------------------------------------------------------

/// Teal ramp: legible on dark and light terminals, and distinct from the
/// red/green fx already uses for pass and fail.
const ramp = [5][3]u8{
    .{ 68, 76, 82 },
    .{ 14, 94, 82 },
    .{ 18, 137, 122 },
    .{ 31, 184, 162 },
    .{ 95, 240, 214 },
};

const month_names = [12][]const u8{
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
};

const row_names = [7][]const u8{ "Su", "Mo", "Tu", "We", "Th", "Fr", "Sa" };

fn levelFor(tokens: u64, peak: u64) u3 {
    if (tokens == 0 or peak == 0) return 0;
    const quarter = peak / 4;
    if (quarter == 0) return 4;
    if (tokens <= quarter) return 1;
    if (tokens <= quarter * 2) return 2;
    if (tokens <= quarter * 3) return 3;
    return 4;
}

fn writeCell(writer: *std.Io.Writer, level: u3, color: bool) !void {
    const glyph: []const u8 = if (level == 0) "\u{25a1}" else "\u{25a0}";
    if (!color) {
        try writer.writeAll(glyph);
        return;
    }
    const rgb = ramp[level];
    try writer.print("\x1b[38;2;{d};{d};{d}m{s}\x1b[0m", .{ rgb[0], rgb[1], rgb[2], glyph });
}

fn writeTokens(writer: *std.Io.Writer, n: u64) !void {
    const value: f64 = @floatFromInt(n);
    if (n >= 1_000_000_000) {
        try writer.print("{d:.2}B", .{value / 1_000_000_000.0});
    } else if (n >= 1_000_000) {
        try writer.print("{d:.1}M", .{value / 1_000_000.0});
    } else if (n >= 1_000) {
        try writer.print("{d:.1}K", .{value / 1_000.0});
    } else {
        try writer.print("{d}", .{n});
    }
}

fn writeDuration(writer: *std.Io.Writer, total_ms: u64) !void {
    const seconds = total_ms / 1000;
    if (seconds >= 3600) {
        try writer.print("{d}h {d}m", .{ seconds / 3600, (seconds % 3600) / 60 });
    } else if (seconds >= 60) {
        try writer.print("{d}m {d}s", .{ seconds / 60, seconds % 60 });
    } else if (seconds > 0) {
        try writer.print("{d}s", .{seconds});
    } else {
        try writer.print("{d}ms", .{total_ms});
    }
}

fn monthOf(day: i64) u4 {
    if (day < 0) return 1;
    const epoch_day = std.time.epoch.EpochDay{ .day = @intCast(day) };
    return epoch_day.calculateYearDay().calculateMonthDay().month.numeric();
}

/// Renders the full panel. `color` is false for pipes and `--json`-adjacent
/// output so the text stays clean when it is not going to a terminal.
pub fn render(alloc: Allocator, data: Data, now_ms: i64, color: bool) ![]u8 {
    return renderWithLayout(alloc, data, now_ms, color, false);
}

/// Keeps all 53 weeks visible inside the interactive TUI's common 80-column
/// viewport. The standalone command retains the more spacious rendering.
pub fn renderCompact(alloc: Allocator, data: Data, now_ms: i64, color: bool) ![]u8 {
    return renderWithLayout(alloc, data, now_ms, color, true);
}

fn renderWithLayout(alloc: Allocator, data: Data, now_ms: i64, color: bool, compact: bool) ![]u8 {
    var out: std.Io.Writer.Allocating = .init(alloc);
    errdefer out.deinit();
    const w = &out.writer;

    const dim = if (color) "\x1b[2m" else "";
    const bold = if (color) "\x1b[1m" else "";
    const reset = if (color) "\x1b[0m" else "";

    const stats = data.stats;
    const today = @divFloor(now_ms, ms_per_day);

    try w.print(" {s}Token activity{s}   {s}last 12 months{s}\n", .{ bold, reset, dim, reset });

    if (stats.turns == 0) {
        try w.print(" {s}No local turns recorded yet.{s}\n", .{ dim, reset });
        try w.print(" {s}The bridge writes ~/.fx/local-usage.jsonl as you use fx; this fills in from there.{s}\n", .{ dim, reset });
        return out.toOwnedSlice();
    }

    try w.writeAll(" Lifetime ");
    try writeTokens(w, stats.lifetime);
    try w.writeAll(" \u{b7} Peak ");
    try writeTokens(w, stats.peak_day);
    try w.print(" \u{b7} Streak {d}d (best {d}d) \u{b7} Longest turn ", .{ stats.streak, stats.best_streak });
    try writeDuration(w, stats.longest_turn_ms);
    try w.writeAll("\n\n");

    // Month header: label a column only where the month turns over, and only
    // when there is room since the previous label.
    const cell_width: usize = if (compact) 1 else 2;
    var header: [weeks * 2]u8 = undefined;
    @memset(&header, ' ');
    var previous_month: u4 = 0;
    var last_label_col: usize = 0;
    var col: usize = 0;
    while (col < weeks) : (col += 1) {
        const column_day = data.first_day + @as(i64, @intCast(col)) * 7;
        if (column_day > today) break;
        const month = monthOf(column_day);
        if (month != previous_month) {
            previous_month = month;
            const at = col * cell_width;
            if ((col == 0 or col - last_label_col >= 3) and at + 3 <= weeks * cell_width) {
                @memcpy(header[at .. at + 3], month_names[month - 1]);
                last_label_col = col;
            }
        }
    }
    try w.print("    {s}{s}{s}\n", .{ dim, std.mem.trimEnd(u8, header[0 .. weeks * cell_width], " "), reset });

    var row: usize = 0;
    while (row < 7) : (row += 1) {
        try w.print(" {s}{s}{s} ", .{ dim, row_names[row], reset });
        col = 0;
        while (col < weeks) : (col += 1) {
            const day = data.first_day + @as(i64, @intCast(col)) * 7 + @as(i64, @intCast(row));
            if (day > today) break;
            const index: usize = @intCast(col * 7 + row);
            const level = levelFor(data.days[index].tokens, stats.peak_day);
            try writeCell(w, level, color);
            if (!compact) try w.writeAll(" ");
        }
        try w.writeAll("\n");
    }

    try w.print("\n   {s}Less{s} ", .{ dim, reset });
    var level: u3 = 0;
    while (level < 5) : (level += 1) {
        try writeCell(w, level, color);
        try w.writeAll(" ");
    }
    try w.print("{s}More{s}\n", .{ dim, reset });

    try w.print("   {s}{d} turn{s} \u{b7} {d} active day{s} \u{b7} in ", .{
        dim,
        stats.turns,
        if (stats.turns == 1) "" else "s",
        stats.active_days,
        if (stats.active_days == 1) "" else "s",
    });
    try writeTokens(w, stats.input);
    try w.writeAll(" \u{b7} out ");
    try writeTokens(w, stats.output);
    try w.print("{s}\n", .{reset});

    if (data.model_count > 0) {
        try w.print("   {s}Models{s}  ", .{ dim, reset });
        for (data.models[0..data.model_count], 0..) |model, i| {
            if (i > 0) try w.writeAll("   ");
            try w.print("{s} ", .{model.name});
            try writeTokens(w, model.tokens);
            try w.print(" {s}({d} turn{s}){s}", .{
                dim,
                model.turns,
                if (model.turns == 1) "" else "s",
                reset,
            });
        }
        try w.writeAll("\n");
    }

    // No metered cost: these tokens were generated on hardware we run.
    try w.print("   {s}Spend   none \u{b7} self-hosted{s}\n\n", .{ dim, reset });

    return out.toOwnedSlice();
}
