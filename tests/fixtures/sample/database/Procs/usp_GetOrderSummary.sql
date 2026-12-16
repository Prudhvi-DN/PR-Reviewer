CREATE OR ALTER PROCEDURE dbo.usp_GetOrderSummary
    @CustomerId INT
AS
BEGIN
    SET NOCOUNT ON;
    -- summary for the customer's order page
    SELECT o.Id, o.Status, c.Name AS CustomerName
    FROM dbo.Orders o
    INNER JOIN dbo.Customers c ON c.Id = o.CustomerId
    WHERE o.CustomerId = @CustomerId;
END
GO
