using Microsoft.EntityFrameworkCore;

namespace Shop.Api.Data;

public class AppDbContext : DbContext
{
    public DbSet<Order> Orders { get; set; } = null!;
    public DbSet<Customer> Customers { get; set; } = null!;

    protected override void OnModelCreating(ModelBuilder modelBuilder)
    {
        modelBuilder.Entity<Order>().ToTable("Orders", "dbo");
        modelBuilder.Entity<Customer>().ToTable("Customers", "dbo");
    }
}
