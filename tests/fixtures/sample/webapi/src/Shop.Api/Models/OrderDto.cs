namespace Shop.Api.Models;

public class OrderDto
{
    public int Id { get; set; }
    public string Status { get; set; } = "";
    public decimal Total { get; set; }
    public string CustomerName { get; set; } = "";
}

public class CreateOrderRequest
{
    public int CustomerId { get; set; }
    public decimal Total { get; set; }
}

public class OrderSummary
{
    public int Id { get; set; }
    public string Status { get; set; } = "";
    public string CustomerName { get; set; } = "";
}

public enum OrderStatus
{
    Pending,
    Paid,
    Shipped
}
