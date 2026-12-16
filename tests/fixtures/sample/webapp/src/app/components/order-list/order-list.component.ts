import { Component } from '@angular/core';
import { OrderService } from '../../services/order.service';

@Component({
  selector: 'app-order-list',
  templateUrl: './order-list.component.html'
})
export class OrderListComponent {
  orders$ = this.orderService.getOrders();

  constructor(private orderService: OrderService) {}
}
