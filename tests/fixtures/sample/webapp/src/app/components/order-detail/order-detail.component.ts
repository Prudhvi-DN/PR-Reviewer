import { Component, OnInit } from '@angular/core';
import { OrderService } from '../../services/order.service';
import { OrderDto } from '../../models/order.model';

@Component({
  selector: 'app-order-detail',
  template: `
    @if (order) {
      <h2>Order {{ order.id }}</h2>
      <p>{{ order.status | titlecase }} — {{ order.total }}</p>
    }
  `
})
export class OrderDetailComponent implements OnInit {
  order?: OrderDto;

  constructor(private orderService: OrderService) {}

  ngOnInit(): void {
    this.orderService.getOrder(1).subscribe(o => (this.order = o));
  }
}
