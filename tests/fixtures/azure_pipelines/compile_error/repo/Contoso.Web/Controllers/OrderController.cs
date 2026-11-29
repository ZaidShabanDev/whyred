using System;
using System.Linq;
using System.Web.Mvc;
using Contoso.Core.Data;
using Contoso.Core.Orders;

namespace Contoso.Web.Controllers
{
    public class OrderController : Controller
    {
        private readonly ContosoDbContext _db;

        public OrderController()
        {
            _db = new ContosoDbContext();
        }

        public ActionResult Index()
        {
            var orders = _db.Orders.OrderByDescending(o => o.CreatedAt).Take(50).ToList();
            return View(orders);
        }

        [HttpPost]
        [ValidateAntiForgeryToken]
        public ActionResult Export(int days = 30)
        {
            var since = DateTime.Today.AddDays(-days);
            var exporter = new OrderExporter(_db);
            var csv = exporter.ExportSince(since);
            return File(csv, "text/csv", $"orders-{DateTime.Today:yyyyMMdd}.csv");
        }
    }
}
