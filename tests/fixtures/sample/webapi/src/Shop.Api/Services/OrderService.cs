using System.Data;
using Dapper;
using Microsoft.EntityFrameworkCore;
using Shop.Api.Data;
using Shop.Api.Models;

namespace Shop.Api.Services;

public class OrderService : IOrderService
{
    private readonly AppDbContext _db;
    private readonly IDbConnection _conn;

    public OrderService(AppDbContext db, IDbConnection conn)
    {
        _db = db;
        _conn = conn;
    }

    public async Task<List<OrderDto>> ListAsync()
    {
        return await _db.Orders.Select(o => ToDto(o)).ToListAsync();
    }

    public async Task<OrderDto?> GetAsync(int id)
    {
        var order = await _db.Orders.FindAsync(id);
        return order is null ? null : ToDto(order);
    }

    public async Task<OrderDto> CreateAsync(CreateOrderRequest request)
    {
        var order = new Order { CustomerId = request.CustomerId, Status = "Pending", Total = request.Total };
        _db.Orders.Add(order);
        await _db.SaveChangesAsync();
        return ToDto(order);
    }

    public async Task<List<OrderSummary>> GetSummaryAsync(int customerId)
    {
        var rows = await _conn.QueryAsync<OrderSummary>("dbo.usp_GetOrderSummary",
            new { CustomerId = customerId }, commandType: CommandType.StoredProcedure);
        return rows.ToList();
    }

    public async Task<int> CountOpenAsync()
    {
        return await _conn.ExecuteScalarAsync<int>("SELECT COUNT(*) FROM dbo.Orders o WHERE o.Status = 'Open'");
    }

    private static OrderDto ToDto(Order o) => new OrderDto
    {
        Id = o.Id,
        Status = o.Status,
        Total = o.Total,
        CustomerName = o.Customer.Name
    };
}
