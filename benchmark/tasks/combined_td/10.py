from distgrid_bench.tools.combined_td import CombinedTDTools
from distgrid_bench.tools.network.network_loader import NetworkLoader
from distgrid_bench.tools.shared_registry import SharedRegistry



def main():
    registry = SharedRegistry()
    combined = CombinedTDTools(registry)
    loader = NetworkLoader(registry)

    print(combined.load_transmission_network())
    print(loader.load_distribution_network(feeder="glover"))
    print(combined.prepare_distribution_for_coupling(feeder="glover"))
    print(combined.create_combined_td_model(transmission_poi_bus=14))
    print(combined.run_combined_td_powerflow(solver="ipopt", tolerance=1e-6, max_iter=1000))
    print(combined.set_combined_td_voltage_limits(
        transmission_vmin_pu=0.99, transmission_vmax_pu=1.01,
        distribution_vmin_pu=0.99, distribution_vmax_pu=1.01))
    print(combined.list_combined_td_voltage_violations(top_k=8))
    print(combined.export_combined_td_results(export_type="violations", file_format="csv"))


if __name__ == "__main__":
    main()
