// Example ASP.NET Core setup. Add the prometheus-net.AspNetCore NuGet package.
// In Program.cs, after app is built and before MapControllers/MapGet routes:
app.UseRouting();
app.UseHttpMetrics();
app.MapMetrics("/metrics");
// The verifier detects prometheus-net `http_requests_received_total` automatically.
