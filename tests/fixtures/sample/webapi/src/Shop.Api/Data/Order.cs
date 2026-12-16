namespace Shop.Api.Data;

public class Order
{
    public int Id { get; set; }
    public int CustomerId { get; set; }
    public string? Status { get; set; }
    public decimal Total { get; set; }
    public DateTime CreatedAt { get; set; }
    public Customer Customer { get; set; } = null!;
}

public class Customer
{
    public int Id { get; set; }
    public string Name { get; set; } = "";
    public string? Email { get; set; }
}
