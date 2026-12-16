export interface OrderDto {
  id: number;
  status: string;
  total: number;
  customerName: string;
}

export interface OrderSummary {
  id: number;
  status: string;
  customerName: string;
}
