using System;
using System.Linq;
using System.Text;
using Contoso.Core.Data;

namespace Contoso.Core.Orders
{
    public class OrderExportService
    {
        private readonly ContosoDbContext _db;

        public OrderExportService(ContosoDbContext db)
        {
            _db = db;
        }

        public byte[] ExportSince(DateTime since)
        {
            var csv = new StringBuilder("OrderId,Customer,Total,CreatedAt\n");
            foreach (var order in _db.Orders.Where(o => o.CreatedAt >= since))
            {
                csv.AppendLine($"{order.Id},{order.CustomerName},{order.Total},{order.CreatedAt:O}");
            }
            return Encoding.UTF8.GetBytes(csv.ToString());
        }
    }
}
