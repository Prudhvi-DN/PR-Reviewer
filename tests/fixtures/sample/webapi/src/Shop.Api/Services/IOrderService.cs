using Shop.Api.Models;

namespace Shop.Api.Services;

public interface IOrderService
{
    Task<List<OrderDto>> ListAsync();
    Task<OrderDto?> GetAsync(int id);
    Task<OrderDto> CreateAsync(CreateOrderRequest request);
    Task<List<OrderSummary>> GetSummaryAsync(int customerId);
}
