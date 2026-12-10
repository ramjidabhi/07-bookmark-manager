// BEGIN auto-monitoring
using Prometheus;
// END auto-monitoring
using Microsoft.Data.Sqlite;

var builder = WebApplication.CreateBuilder(args);
var app = builder.Build();
// BEGIN auto-monitoring
app.UseHttpMetrics();
app.MapMetrics("/metrics");
// END auto-monitoring

var dbPath = Environment.GetEnvironmentVariable("DB_PATH") ?? "bookmarks.db";
var connString = $"Data Source={dbPath}";

// Initialize SQLite table
using (var conn = new SqliteConnection(connString))
{
    conn.Open();
    var cmd = conn.CreateCommand();
    cmd.CommandText = @"
        CREATE TABLE IF NOT EXISTS bookmarks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            category TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    ";
    cmd.ExecuteNonQuery();
}

app.UseDefaultFiles();
app.UseStaticFiles();

// API: Get all bookmarks
app.MapGet("/api/bookmarks", () =>
{
    var list = new List<Bookmark>();
    using var conn = new SqliteConnection(connString);
    conn.Open();
    using var cmd = conn.CreateCommand();
    cmd.CommandText = "SELECT id, title, url, category, created_at FROM bookmarks ORDER BY id DESC";
    using var reader = cmd.ExecuteReader();
    while (reader.Read())
    {
        list.Add(new Bookmark(
            reader.GetInt64(0),
            reader.GetString(1),
            reader.GetString(2),
            reader.GetString(3),
            reader.GetString(4)
        ));
    }
    return Results.Ok(list);
});

// API: Create bookmark
app.MapPost("/api/bookmarks", (BookmarkCreate req) =>
{
    if (string.IsNullOrWhiteSpace(req.Title) || string.IsNullOrWhiteSpace(req.Url))
    {
        return Results.BadRequest(new { error = "Title and URL are required" });
    }

    var url = req.Url.Trim();
    if (!url.StartsWith("http://") && !url.StartsWith("https://"))
    {
        url = "https://" + url;
    }

    using var conn = new SqliteConnection(connString);
    conn.Open();
    using var cmd = conn.CreateCommand();
    cmd.CommandText = @"
        INSERT INTO bookmarks (title, url, category)
        VALUES (@title, @url, @category);
        SELECT last_insert_rowid();
    ";
    cmd.Parameters.AddWithValue("@title", req.Title.Trim());
    cmd.Parameters.AddWithValue("@url", url);
    cmd.Parameters.AddWithValue("@category", string.IsNullOrWhiteSpace(req.Category) ? "General" : req.Category.Trim());
    
    var id = (long)(cmd.ExecuteScalar() ?? 0);
    return Results.Created($"/api/bookmarks/{id}", new { id, title = req.Title, url, category = req.Category });
});

// API: Delete bookmark
app.MapDelete("/api/bookmarks/{id:long}", (long id) =>
{
    using var conn = new SqliteConnection(connString);
    conn.Open();
    using var cmd = conn.CreateCommand();
    cmd.CommandText = "DELETE FROM bookmarks WHERE id = @id";
    cmd.Parameters.AddWithValue("@id", id);
    var affected = cmd.ExecuteNonQuery();
    return affected > 0 ? Results.Ok(new { message = "Deleted" }) : Results.NotFound();
});

app.Run();

record Bookmark(long Id, string Title, string Url, string Category, string CreatedAt);
record BookmarkCreate(string Title, string Url, string? Category);
