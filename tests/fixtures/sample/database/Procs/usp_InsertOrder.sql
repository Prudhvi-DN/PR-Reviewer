CREATE OR ALTER PROCEDURE dbo.usp_InsertOrder
    @CustomerId INT,
    @Total DECIMAL(18,2)
AS
BEGIN
    INSERT INTO dbo.Orders (CustomerId, Status, Total)
    VALUES (@CustomerId, 'Pending', @Total);
END
GO
