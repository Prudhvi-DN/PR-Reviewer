using Shop.Api.Services;

namespace Shop.Api.Tests;

public class OrderServiceTests
{
    private readonly OrderService _service;

    public OrderServiceTests(OrderService service)
    {
        _service = service;
    }

    public async Task ListAsync_returns_orders()
    {
        var result = await _service.ListAsync();
    }
}
